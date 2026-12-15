"""Python wrapper for interacting with Tech devices via the eModul API."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import TYPE_CHECKING, Any, cast

from aiohttp import ClientError, ClientTimeout

if TYPE_CHECKING:  # pragma: no cover - imported for type checking only
    from aiohttp import ClientResponse, ClientSession
else:  # pragma: no cover
    ClientSession = Any

from .const import (
    API_TIMEOUT,
    MENU_PIN_REJECTION_STATUS,
    MENU_REFRESH_INTERVAL,
    MENU_REFUSED_RETRY_INTERVAL,
    MENU_ROOT_ELEMENT_ID,
    MENU_TYPES,
    MODULE_DATA_CACHE_TTL,
    TECH_SUPPORTED_LANGUAGES,
)
from .schedules import PERMANENT_CONST_TEMP_TIME, schedule_snapshot

_LOGGER = logging.getLogger(__name__)

# A menu code travels in the request path, as ``.../menu/MS/0:<code>``, and the
# path is logged. The code is a credential of the same kind as the token, so it
# is masked out of anything logged here -- the element id stays, it is not
# secret, and the documented multi-element form has one code per pair.
_MENU_PIN_SEGMENT = re.compile(r"(?<=\d:)[^,/]+")

# An identifier in a request path: the numeric account, zone, tile and menu
# item ids, and the hexadecimal controller id. A reader needs the route and the
# resource it addressed, never the value, so anything shaped like one is
# replaced before the path reaches a log line.
_ID_SEGMENT = re.compile(r"^(?:\d+|[0-9a-fA-F]{8,})$")

# What a request that carries no path of its own is called in a log line.
_UNKNOWN_ENDPOINT = "<unknown endpoint>"


def _redact_menu_pin(path: str) -> str:
    """Mask any menu code carried in a path.

    Args:
        path: Request path, possibly holding an ``<element id>:<code>`` segment.

    Returns:
        The path with every such segment's code replaced by a placeholder.

    """
    return _MENU_PIN_SEGMENT.sub("**REDACTED**", path)


def _mask_identifier(segment: str) -> str:
    """Return ``{id}`` in place of an identifier-shaped path segment.

    Args:
        segment: One path segment of an API request.

    Returns:
        The placeholder for an identifier, or the segment itself when it reads
        as a route name.

    """
    return "{id}" if _ID_SEGMENT.match(segment) else segment


def _safe_api_endpoint(request_path: str) -> str:
    """Return the route a request addressed, with every identifier replaced.

    Args:
        request_path: Request path, with or without a query string.

    Returns:
        The route with named placeholders where the client puts identifiers,
        for example
        ``users/{user_id}/modules/{module_id}/zones/{zone_id}/local_schedule``.
        A route family this module does not describe keeps its family name and
        masks everything below it, so a route added later still produces a
        usable log line without publishing what it carried. A request with no
        path answers ``<unknown endpoint>``.

    """
    path = request_path.split("?", 1)[0].split("#", 1)[0]
    parts = [part for part in path.strip("/").split("/") if part]
    if not parts:
        return _UNKNOWN_ENDPOINT

    if parts == ["authentication"]:
        return "authentication"

    if parts[0] == "i18n":
        # The language names which catalog was asked for. It is not a secret,
        # and it is what makes a catalog that answers with an error
        # diagnosable.
        return "/".join(parts)

    if len(parts) < 3 or parts[0] != "users" or parts[2] != "modules":
        # A route family this module does not describe: a segment below the
        # family could be a value rather than a route name, so all of them are
        # masked and only the family stays readable.
        return "/".join([parts[0], *("{id}" for _ in parts[1:])])

    template = ["users/{user_id}/modules"]
    rest = parts[3:]
    if rest:
        template.append("{module_id}")
        rest = rest[1:]

    if rest[:1] == ["zones"]:
        template.append("zones")
        rest = rest[1:]
        if rest:
            template.append("{zone_id}")
            rest = rest[1:]
    elif rest[:1] == ["menu"] and len(rest) > 1 and rest[1] in MENU_TYPES:
        template.append(f"menu/{rest[1]}")
        rest = rest[2:]
        if len(rest) > 1 and rest[0] == "ido":
            template.append("ido/{item_id}")
            rest = rest[2:]
        elif rest:
            # ``0:1989`` pairs an element id with a menu code. The element id
            # is not a secret and names the item that failed; the code is a
            # credential and is masked.
            template.append(_redact_menu_pin(rest[0]))
            rest = rest[1:]

    return "/".join([*template, *(_mask_identifier(segment) for segment in rest)])


def _safe_response_kind(body: str) -> str:
    """Describe an API error response without logging sensitive values.

    Args:
        body: Response body the API answered with.

    Returns:
        Which kind of answer it was: ``empty response``, ``non-JSON response``,
        ``JSON error response`` or ``JSON response``. The body itself never
        reaches the description.

    """
    if not body:
        return "empty response"

    try:
        data = json.loads(body)
    except ValueError:
        return "non-JSON response"

    if isinstance(data, dict) and "error" in data:
        return "JSON error response"

    return "JSON response"


class Tech:
    """Main class to perform Tech API requests."""

    TECH_API_URL = "https://emodul.eu/api/v1/"

    def __init__(
        self,
        session: ClientSession,
        user_id: str | None = None,
        token: str | None = None,
        base_url: str = TECH_API_URL,
        menu_codes: dict[str, str] | None = None,
    ) -> None:
        """Initialise the Tech API client.

        Args:
            session: aiohttp client session used for HTTP requests.
            user_id: Optional user identifier returned by authentication.
            token: Optional bearer token returned by authentication.
            base_url: Base URL for the Tech API endpoints.
            menu_codes: Optional mapping of menu type (``MU``, ``MI``, ``MS``,
                ``MP``) to the code the user supplied for that tree. A tree
                whose code is absent is simply not retried; an empty mapping is
                the behaviour of every entry configured before codes existed.

        """
        _LOGGER.debug("Init Tech")
        self.headers = {"Accept": "application/json", "Accept-Encoding": "gzip"}
        self.base_url = base_url
        self.session = session
        # Bound every request so a stalled cloud connection cannot hang the
        # config flow or entry setup, which run outside the coordinator timeout.
        self.timeout = ClientTimeout(total=API_TIMEOUT)
        self.authenticated: bool = False
        # The codes are read here rather than passed per call so that one place
        # holds them for both the read path (a refused tree) and the write path
        # (a locked item's ``pin``), whatever platform issued the write.
        self.menu_codes: dict[str, str] = dict(menu_codes or {})
        # The trees whose configured code the controller would not accept during
        # the last fetch. Only these are worth telling the user about: a tree
        # nobody gave a code for is refused like any other unavailable menu, and
        # has been since long before codes existed.
        self.menu_code_rejections: set[str] = set()
        if user_id and token:
            self.user_id = user_id
            self.token = token
            self.headers.setdefault("Authorization", f"Bearer {token}")
            self.authenticated = True
        # Serialises concurrent module_data refreshes (the platforms set up in
        # parallel) so they coalesce onto a single fetch instead of stampeding.
        self.update_lock = asyncio.Lock()
        self.modules: dict[str, dict[str, Any]] = {}
        # Per-controller bookkeeping for the menu trees, which are refreshed on
        # their own cadence (see MENU_REFRESH_INTERVAL): when they were last
        # fetched, whether a write is waiting to be confirmed, which trees
        # refused to answer and when, and the last items each tree answered
        # with -- reused when a tree fails, so its entities keep their values
        # and are not counted as unreported.
        self.menu_state: dict[str, dict[str, Any]] = {}

    def _menu_state_for(self, module_udid: str) -> dict[str, Any]:
        """Return the menu bookkeeping for ``module_udid``, creating it once."""
        return self.menu_state.setdefault(
            module_udid,
            {"fetched_at": None, "dirty": True, "refused": {}, "by_tree": {}},
        )

    def mark_menus_dirty(self, module_udid: str) -> None:
        """Ask for the menu trees to be fetched on the next refresh."""
        self._menu_state_for(module_udid)["dirty"] = True

    def _menus_due(self, module_udid: str) -> bool:
        """Return whether the menu trees should be fetched on this refresh."""
        state = self._menu_state_for(module_udid)
        fetched_at = state["fetched_at"]
        return (
            state["dirty"]
            or fetched_at is None
            or time.monotonic() - fetched_at >= MENU_REFRESH_INTERVAL
        )

    async def _json_object(self, response: ClientResponse) -> dict[str, Any]:
        """Return the body of an endpoint that answers with an object.

        aiohttp types ``json()`` as ``Any``, so the narrowing has to happen
        somewhere and this is the one place it does. It is used only for the
        endpoints whose payload is an object: the account's module list is an
        array, and :meth:`list_modules` reads that one without this.

        Args:
            response: The response whose body to read.

        Returns:
            The parsed body.

        """
        return cast("dict[str, Any]", await response.json())

    async def get(self, request_path: str) -> dict[str, Any]:
        """Perform a GET request against the Tech API.

        Args:
            request_path: Relative path appended to the base URL.

        Returns:
            Parsed JSON response.

        Raises:
            TechError: Raised when the API responds with a non-200 status code.

        """
        url = self.base_url + request_path
        _LOGGER.debug("Sending GET request: %s", _safe_api_endpoint(request_path))
        async with self.session.get(
            url, headers=self.headers, timeout=self.timeout
        ) as response:
            if response.status != 200:
                body = await response.text()
                _LOGGER.warning(
                    "Tech API GET %s returned HTTP %s (%s)",
                    _safe_api_endpoint(request_path),
                    response.status,
                    _safe_response_kind(body),
                )
                raise TechError(response.status, body)

            return await self._json_object(response)

    async def post(self, request_path: str, post_data: str) -> dict[str, Any]:
        """Send a POST request against the Tech API with JSON payload string.

        Args:
            request_path: Relative path appended to the base URL.
            post_data: Raw JSON payload encoded as a string.

        Returns:
            Parsed JSON response.

        Raises:
            TechError: Raised when the API responds with a non-200 status code.

        """
        url = self.base_url + request_path
        _LOGGER.debug("Sending POST request: %s", _safe_api_endpoint(request_path))
        async with self.session.post(
            url, data=post_data, headers=self.headers, timeout=self.timeout
        ) as response:
            if response.status != 200:
                body = await response.text()
                _LOGGER.warning(
                    "Tech API POST %s returned HTTP %s (%s)",
                    _safe_api_endpoint(request_path),
                    response.status,
                    _safe_response_kind(body),
                )
                raise TechError(response.status, body)

            return await self._json_object(response)

    async def authenticate(self, username: str, password: str) -> bool:
        """Authenticate the user with the provided credentials.

        Args:
            username: Account username.
            password: Account password.

        Returns:
            ``True`` when authentication succeeded.

        Raises:
            TechLoginError: When the API returns an authentication error.

        """
        path = "authentication"
        post_data = json.dumps({"username": username, "password": password})
        try:
            result = await self.post(path, post_data)
            self.authenticated = bool(result["authenticated"])
            if self.authenticated:
                self.user_id = str(result["user_id"])
                self.token = result["token"]
                self.headers = {
                    "Accept": "application/json",
                    "Accept-Encoding": "gzip",
                    "Authorization": f"Bearer {self.token}",
                }
        except TechError as err:
            raise TechLoginError(401, "Unauthorized") from err
        return self.authenticated

    async def list_modules(self) -> list[dict[str, Any]]:
        """Return the list of modules available for the authenticated user.

        Returns:
            The account's controllers, as the API lists them.

        Raises:
            TechError: If the client is not currently authenticated.

        """
        if self.authenticated:
            # Construct the path for the user's modules
            path = f"users/{self.user_id}/modules"
            # Make a GET request to retrieve the modules
            result = await self.get(path)
        else:
            # Raise an error if the user is not authenticated
            raise TechError(401, "Unauthorized")
        # This endpoint answers with an array, not an object, unlike every other
        # one the client reads through get().
        return cast("list[dict[str, Any]]", result)

    # Asynchronous function to retrieve module data
    async def get_module_data(self, module_udid: str) -> dict[str, Any]:
        """Return a full module payload for ``module_udid``.

        Args:
            module_udid: Tech module identifier.

        Returns:
            Parsed JSON response representing the module.

        Raises:
            TechError: If the client is not currently authenticated.

        """
        # No identifier in this line: the client belongs to one controller, so
        # the module id would only repeat what the entry already says, and it
        # is the one value the diagnostics redact.
        _LOGGER.debug("Getting module data")
        if self.authenticated:
            path = f"users/{self.user_id}/modules/{module_udid}"
            result = await self.get(path)
        else:
            raise TechError(401, "Unauthorized")
        return result

    async def get_translations(self, language: str) -> dict[str, Any]:
        """Retrieve the translation pack for ``language``.

        If the requested language is unsupported, ``en`` will be used.

        Args:
            language: Two-letter language code.

        Returns:
            Parsed JSON response containing translation data.

        Raises:
            TechError: If the client is not currently authenticated.

        """

        if language not in TECH_SUPPORTED_LANGUAGES:
            _LOGGER.debug("Language %s not supported. Switching to default", language)
            language = "en"

        _LOGGER.debug("Getting %s language", language)

        if self.authenticated:
            path = f"i18n/{language}"
            result = await self.get(path)
        else:
            raise TechError(401, "Unauthorized")
        return result

    async def get_module_zones(self, module_udid: str) -> dict[int, dict[str, Any]]:
        """Return the cached zones dictionary for ``module_udid``.

        Args:
            module_udid: Tech module identifier.

        Returns:
            Mapping of zone identifier to zone payload.

        """

        module = await self.module_data(module_udid)
        return cast("dict[int, dict[str, Any]]", module["zones"])

    async def get_module_tiles(self, module_udid: str) -> dict[int, dict[str, Any]]:
        """Return the cached tiles dictionary for ``module_udid``.

        Args:
            module_udid: Tech module identifier.

        Returns:
            Mapping of tile identifier to tile payload.

        """

        module = await self.module_data(module_udid)
        return cast("dict[int, dict[str, Any]]", module["tiles"])

    async def module_data(
        self, module_udid: str, force: bool = False
    ) -> dict[str, Any]:
        """Refresh module zones, tiles and menus and return the cached payload.

        Concurrent callers are serialised through :attr:`update_lock`, and a
        payload fetched within :data:`const.MODULE_DATA_CACHE_TTL` seconds is
        reused as-is. This collapses the burst of per-platform setup calls onto
        a single cloud refresh instead of one full (rate-limited) fetch each.
        The coordinator passes ``force=True`` to refresh on its own polling
        cadence regardless of cache age.

        Args:
            module_udid: Tech module identifier.
            force: When ``True``, bypass the freshness check and always refetch.

        Returns:
            Dictionary containing ``zones``, ``tiles`` and ``menus`` entries.

        """
        async with self.update_lock:
            cache = self.modules.setdefault(
                module_udid,
                {
                    "last_update": None,
                    "zones": {},
                    "tiles": {},
                    "menus": {},
                    "reported": {"zones": set(), "tiles": set(), "menus": set()},
                    "menu_code_rejections": set(),
                },
            )

            last_update = cache.get("last_update")
            if (
                not force
                and last_update is not None
                and time.monotonic() - last_update < MODULE_DATA_CACHE_TTL
            ):
                _LOGGER.debug("Reusing cached module data")
                return cache

            _LOGGER.debug("Updating module zones & tiles")
            result = await self.get_module_data(module_udid)

            zones_envelope = result.get("zones")
            raw_zones = (
                zones_envelope.get("elements", [])
                if isinstance(zones_envelope, dict)
                else []
            )
            if not isinstance(raw_zones, list):
                raw_zones = []
            visible_zones = [
                zone
                for zone in raw_zones
                if isinstance(zone, dict)
                and isinstance(zone.get("zone"), dict)
                and "id" in zone["zone"]
                and zone["zone"].get("visibility")
                and zone["zone"].get("zoneState") != "zoneUnregistered"
            ]

            if visible_zones:
                _LOGGER.debug("Updating %s zones", len(visible_zones))
                cache["zones"].update(
                    {zone["zone"]["id"]: zone for zone in visible_zones}
                )

            raw_tiles = result.get("tiles", [])
            visible_tiles = [
                tile for tile in raw_tiles if tile and tile.get("visibility")
            ]

            if visible_tiles:
                _LOGGER.debug("Updating %s tiles", len(visible_tiles))
                cache["tiles"].update({tile["id"]: tile for tile in visible_tiles})

            if self._menus_due(module_udid):
                menu_items = await self._fetch_menu_data(module_udid)
                state = self._menu_state_for(module_udid)
                state["fetched_at"] = time.monotonic()
                # A write stays "dirty" until the controller stops reporting an
                # item as changing, so the confirmation is picked up on the
                # next poll rather than up to MENU_REFRESH_INTERVAL later.
                state["dirty"] = state.get("fetch_failed", False) or any(
                    item.get("duringChange") in ("t", True)
                    for item in menu_items.values()
                )
                # Recorded whatever the outcome: a tree whose code starts being
                # accepted has to lose its notice, so the empty case matters as
                # much as the populated one.
                cache["menu_code_rejections"] = set(self.menu_code_rejections)
            else:
                _LOGGER.debug("Menu trees are fresh; reusing them")
                menu_items = {
                    key: item
                    for tree_items in self._menu_state_for(module_udid)[
                        "by_tree"
                    ].values()
                    for key, item in tree_items.items()
                }
            if menu_items:
                _LOGGER.debug("Updating %s menu items", len(menu_items))
                cache.setdefault("menus", {}).update(menu_items)

            # What the controller reported *this* poll, as opposed to what the
            # cache has accumulated: a zone or tile it stops reporting stays in
            # the cache, so that its entities keep their last values, while
            # being absent here -- which is what tells the removal to happen.
            #
            # What counts is what the controller sent, not what the builders
            # chose to show. ``visibility`` is the eModul app's presentation
            # choice, and a zone can be unregistered while it is still the
            # controller's own, so neither means the entry has gone: both are
            # reversible, from the app or from the controller, and reading them
            # as an absence is what used to remove entities that then came back.
            # Home Assistant has its own way to hide an entity, and the user can
            # use it.
            cache["reported"] = {
                "zones": {
                    zone["zone"]["id"]
                    for zone in raw_zones
                    if zone and zone.get("zone") and zone["zone"].get("id") is not None
                },
                "tiles": {
                    tile["id"]
                    for tile in raw_tiles
                    if tile and tile.get("id") is not None
                },
                "menus": set(menu_items),
            }

            # Schedule consumers must use this refresh alone: the legacy zone
            # cache above accumulates entries, including zones removed later.
            cache["schedules"] = schedule_snapshot(zones_envelope)
            cache["last_update"] = time.monotonic()
            return cache

    @staticmethod
    def _menu_tree_is_gated(elements: list[Any]) -> bool:
        """Return whether a menu answer is a tree held back behind a code.

        A gated tree is answered with its root alone, and that root carries
        ``params.password``. The value there is a marker rather than the code --
        the demo controllers answer ``"password"``, and the eModul app overwrites
        it with ``"validate"`` before prompting -- so it says "this menu needs a
        code", not which one. It is the signal the app reads to decide to ask,
        mirrored here.

        Args:
            elements: The elements the tree answered with.

        Returns:
            ``True`` when the tree's root is holding the rest of the tree back.

        """
        for element in elements:
            if not isinstance(element, dict):
                continue
            if element.get("id") != MENU_ROOT_ELEMENT_ID:
                continue
            params = element.get("params")
            if isinstance(params, dict) and params.get("password"):
                return True
        return False

    async def _unlock_menu_tree(
        self,
        menu_type: str,
        module_udid: str,
        path: str,
        elements: list[Any],
    ) -> tuple[list[Any], bool]:
        """Retry a gated tree with the code the user supplied for it.

        The request is the documented one, ``.../{tree}/0:<code>``, which is also
        exactly what the eModul app builds. A code the controller does not accept
        is answered with the documented ``422 Invalid parameter pin`` -- the same
        answer the write path gives for one -- and since ``Tech.get`` raises on it,
        it is caught here: nothing else about the tree changes, so it keeps the
        root it handed over and the code is reported.

        Args:
            menu_type: Menu tree being fetched, e.g. ``"MS"``.
            module_udid: Tech module identifier, for the log line.
            path: The tree's request path, which ends in a slash.
            elements: The root-only answer the tree gave without a code.

        Returns:
            The unlocked elements, or the ones given when there is no code to
            try, and whether the code was rejected.

        """
        code = self.menu_codes.get(menu_type)
        if code is None:
            _LOGGER.debug(
                "Menu tree %s is behind a code and none is configured for it",
                menu_type,
            )
            return elements, False
        try:
            result = await self.get(f"{path}{MENU_ROOT_ELEMENT_ID}:{code}")
        except TechError as err:
            # 422 is the API's "the pin is wrong"; anything else is a fault of a
            # different kind and belongs to the caller's own handling.
            if getattr(err, "status_code", None) != MENU_PIN_REJECTION_STATUS:
                raise
            _LOGGER.warning(
                "The %s menu did not accept the configured code",
                menu_type,
            )
            return elements, True
        unlocked = result.get("data", {}).get("elements")
        if not unlocked:
            # An answer with no elements is not an unlock either.
            _LOGGER.warning(
                "The %s menu stayed locked with the configured code",
                menu_type,
            )
            return elements, True
        _LOGGER.debug(
            "The %s menu opened with the configured code",
            menu_type,
        )
        return unlocked, False

    async def _fetch_menu_data(self, module_udid: str) -> dict[str, dict[str, Any]]:
        """Fetch menu items from all configured menu types.

        A tree the account may not read answers with a message instead of
        elements, and there is nothing to retry for it. A tree held behind a code
        answers differently: with its root alone, and the root carries
        ``params.password`` -- the marker the eModul app reads to decide to ask
        for the code. Where the user supplied a code for such a tree the request
        is retried once with the code in the path; a tree with no code is never
        retried, and nothing is retried in a loop. A code the controller rejects
        is recorded on :attr:`menu_code_rejections`.

        Args:
            module_udid: Tech module identifier.

        Returns:
            Mapping of ``{menu_type}_{item_id}`` to menu item payload.

        """
        items: dict[str, dict[str, Any]] = {}
        rejections: set[str] = set()
        state = self._menu_state_for(module_udid)
        by_tree: dict[str, dict[str, dict[str, Any]]] = state["by_tree"]
        refused: dict[str, float] = state["refused"]
        state["fetch_failed"] = False
        for menu_type in MENU_TYPES:
            refused_at = refused.get(menu_type)
            if (
                refused_at is not None
                and time.monotonic() - refused_at < MENU_REFUSED_RETRY_INTERVAL
            ):
                continue
            try:
                path = f"users/{self.user_id}/modules/{module_udid}/menu/{menu_type}/"
                result = await self.get(path)
                elements = result.get("data", {}).get("elements")
                if elements is None and menu_type in by_tree:
                    # A tree that has answered before and now comes back empty
                    # is a passing fault on the eModul side, not a tree the
                    # account may not read. It keeps its last items and is asked
                    # again on the next poll: skipping it for an hour would leave
                    # its items unreported for longer than REMOVAL_MISSES, and
                    # the integration would remove every entity built from it.
                    _LOGGER.debug(
                        "Menu tree %s answered without elements; keeping its "
                        "last items: %s",
                        menu_type,
                        result,
                    )
                    items.update(by_tree[menu_type])
                    state["fetch_failed"] = True
                    continue
                if elements is None:
                    refused[menu_type] = time.monotonic()
                    # A tree the account may not read can answer with a message
                    # rather than elements -- "missing items in MP menu" is what
                    # it says for a manufacturer tree -- which is worth seeing in
                    # a debug log beside the trees that do answer. There is no
                    # password element to pair a code with, so nothing is retried
                    # and nothing is reported: this is how those menus have always
                    # behaved.
                    _LOGGER.debug(
                        "Menu tree %s answered without elements: %s",
                        menu_type,
                        result,
                    )
                    continue
                refused.pop(menu_type, None)
                if self._menu_tree_is_gated(elements):
                    elements, rejected = await self._unlock_menu_tree(
                        menu_type, module_udid, path, elements
                    )
                    if rejected:
                        rejections.add(menu_type)
                tree_items: dict[str, dict[str, Any]] = {}
                for element in elements:
                    if not isinstance(element, dict):
                        continue
                    item_id = element.get("id")
                    if item_id is not None:
                        tree_items[f"{menu_type}_{item_id}"] = element
                by_tree[menu_type] = tree_items
                items.update(tree_items)
                _LOGGER.debug(
                    "Menu tree %s carries %s items",
                    menu_type,
                    len(elements),
                )
            except TechError:
                _LOGGER.debug("Menu type %s not available", menu_type)
                # Keep what the tree last answered with, so a passing error does
                # not count its entities as unreported.
                items.update(by_tree.get(menu_type, {}))
            except (ClientError, TimeoutError) as err:
                # A connection fault or a slow answer on one tree used to
                # escape and fail the whole poll, tiles included. The tree keeps
                # its last items and the next refresh asks again.
                _LOGGER.debug(
                    "Menu tree %s could not be fetched (%s); keeping its last items",
                    menu_type,
                    type(err).__name__,
                )
                items.update(by_tree.get(menu_type, {}))
                state["fetch_failed"] = True
        self.menu_code_rejections = rejections
        return items

    async def get_module_menus(self, module_udid: str) -> dict[str, dict[str, Any]]:
        """Return the cached menu items dictionary for ``module_udid``.

        Args:
            module_udid: Tech module identifier.

        Returns:
            Mapping of menu item key to menu item payload.

        """
        module = await self.module_data(module_udid)
        return cast("dict[str, dict[str, Any]]", module["menus"])

    async def set_menu_value(
        self,
        module_udid: str,
        menu_type: str,
        ido: int,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        """Update a menu parameter via the Tech API.

        Args:
            module_udid: Tech module identifier.
            menu_type: Menu type (MU, MI, MS, MP).
            ido: Parameter identifier.
            data: Payload to send (varies by menu item type).

        Returns:
            Parsed JSON response from the API.

        """
        code = self.menu_codes.get(menu_type)
        # The write path carries the code as a body field rather than a path
        # segment: "when a menu item is locked you need to attach a pin", as
        # {"pin": 1234, "value": 25}, and a pin the controller rejects is the
        # documented 422 that ``post`` raises as a TechError. Attaching it here
        # covers every platform that writes a menu item, so a control in a
        # gated tree works the same as one in a served tree.
        payload = {**data, "pin": code} if code is not None else data
        # Deliberately logs ``data`` and not ``payload``: the code is a
        # credential and must not reach a log line, so only its presence is
        # recorded.
        _LOGGER.debug(
            "Setting menu value for %s/%s%s: %s",
            menu_type,
            ido,
            " with a menu code" if code is not None else "",
            data,
        )
        if self.authenticated:
            path = (
                f"users/{self.user_id}/modules/{module_udid}/menu/{menu_type}/ido/{ido}"
            )
            result = await self.post(path, json.dumps(payload))
            _LOGGER.debug(result)
            # Fetch the trees on the next poll so the write is confirmed (or
            # reverted) within a minute, not at the next scheduled refresh.
            self.mark_menus_dirty(module_udid)
        else:
            raise TechError(401, "Unauthorized")
        return result

    async def get_zone(self, module_udid: str, zone_id: int) -> dict[str, Any]:
        """Return a single zone payload.

        Args:
            module_udid: Tech module identifier.
            zone_id: Numeric zone identifier.

        Returns:
            Cached zone dictionary.

        """
        await self.get_module_zones(module_udid)
        return cast("dict[str, Any]", self.modules[module_udid]["zones"][zone_id])

    async def get_tile(self, module_udid: str, tile_id: int) -> dict[str, Any]:
        """Return a single tile payload.

        Args:
            module_udid: Tech module identifier.
            tile_id: Numeric tile identifier.

        Returns:
            Cached tile dictionary.

        """
        await self.get_module_tiles(module_udid)
        return cast("dict[str, Any]", self.modules[module_udid]["tiles"][tile_id])

    async def set_const_temp(
        self, module_udid: str, zone_id: int, target_temp: float
    ) -> dict[str, Any]:
        """Set the constant temperature of a zone.

        Args:
            module_udid: Tech module identifier.
            zone_id: Numeric zone identifier.
            target_temp: Temperature in °C to maintain.

        Returns:
            Parsed JSON response from the API.

        """
        _LOGGER.debug("Setting zone constant temperature…")
        if self.authenticated:
            path = f"users/{self.user_id}/modules/{module_udid}/zones"
            data = {
                "mode": {
                    "id": self.modules[module_udid]["zones"][zone_id]["mode"]["id"],
                    "parentId": zone_id,
                    "mode": "constantTemp",
                    "constTempTime": 60,
                    "setTemperature": int(target_temp * 10),
                    "scheduleIndex": 0,
                }
            }
            _LOGGER.debug(data)
            result = await self.post(path, json.dumps(data))
            _LOGGER.debug(result)
        else:
            raise TechError(401, "Unauthorized")
        return result

    async def set_zone(
        self, module_udid: str, zone_id: int, on: bool = True
    ) -> dict[str, Any]:
        """Toggle a zone on or off.

        Args:
            module_udid: Tech module identifier.
            zone_id: Numeric zone identifier.
            on: ``True`` to turn the zone on, ``False`` to turn it off.

        Returns:
            Parsed JSON response from the API.

        """
        _LOGGER.debug("Turing zone on/off: %s", on)
        if self.authenticated:
            path = f"users/{self.user_id}/modules/{module_udid}/zones"
            data = {"zone": {"id": zone_id, "zoneState": "zoneOn" if on else "zoneOff"}}
            _LOGGER.debug(data)
            result = await self.post(path, json.dumps(data))
            _LOGGER.debug(result)
        else:
            raise TechError(401, "Unauthorized")
        return result

    async def set_zone_constant(
        self,
        module_udid: str,
        zone_id: int,
        mode_id: int,
        target_temp: float,
        duration_minutes: int | None = None,
    ) -> dict[str, Any]:
        """Set a zone to a constant temperature, optionally for a limited time.

        Args:
            module_udid: Tech module identifier.
            zone_id: Numeric zone identifier.
            mode_id: Identifier of the zone's mode object, supplied by the caller.
            target_temp: Temperature in °C to maintain.
            duration_minutes: Minutes to hold the temperature for; ``None`` or
                ``0`` keeps it until changed.

        Returns:
            Parsed JSON response from the API.

        Raises:
            TechError: If the client is not currently authenticated.

        """
        if not self.authenticated:
            raise TechError(401, "Unauthorized")
        timed = bool(duration_minutes)
        data = {
            "mode": {
                "id": mode_id,
                "parentId": zone_id,
                "mode": "timeLimit" if timed else "constantTemp",
                "constTempTime": duration_minutes
                if timed
                else PERMANENT_CONST_TEMP_TIME,
                "setTemperature": round(target_temp * 10),
                "scheduleIndex": 0,
            }
        }
        path = f"users/{self.user_id}/modules/{module_udid}/zones"
        _LOGGER.debug("Setting zone %s constant temperature: %s", zone_id, data)
        result = await self.post(path, json.dumps(data))
        _LOGGER.debug(result)
        return result

    async def set_zone_local_schedule(
        self,
        module_udid: str,
        zone_id: int,
        mode_id: int,
        schedule: dict[str, Any],
    ) -> dict[str, Any]:
        """Write a zone's local schedule.

        Args:
            module_udid: Tech module identifier.
            zone_id: Numeric zone identifier.
            mode_id: Identifier of the zone's mode object, supplied by the caller.
            schedule: Local schedule payload to store on the zone.

        Returns:
            Parsed JSON response from the API.

        Raises:
            TechError: If the client is not currently authenticated.

        """
        if not self.authenticated:
            raise TechError(401, "Unauthorized")
        path = (
            f"users/{self.user_id}/modules/{module_udid}/zones/{zone_id}/local_schedule"
        )
        data = {"modeId": mode_id, "schedule": schedule}
        _LOGGER.debug("Setting zone %s local schedule: %s", zone_id, data)
        result = await self.post(path, json.dumps(data))
        _LOGGER.debug(result)
        return result

    # Six inputs are the API's contract, and the caller passes them positionally,
    # so the rule's five-argument shape cannot express this write.
    async def set_zone_global_schedule(  # noqa: PLR0917
        self,
        module_udid: str,
        zone_id: int,
        mode_id: int,
        schedule: dict[str, Any],
        schedule_name: str,
        set_in_zones: list[dict[str, int]],
    ) -> dict[str, Any]:
        """Write a zone's global schedule and the zones it applies to.

        Args:
            module_udid: Tech module identifier.
            zone_id: Numeric zone identifier.
            mode_id: Identifier of the zone's mode object, supplied by the caller.
            schedule: Global schedule payload to store.
            schedule_name: Name the schedule is given on the controller.
            set_in_zones: Zones the schedule is assigned to.

        Returns:
            Parsed JSON response from the API.

        Raises:
            TechError: If the client is not currently authenticated.

        """
        if not self.authenticated:
            raise TechError(401, "Unauthorized")
        path = (
            f"users/{self.user_id}/modules/{module_udid}/zones/"
            f"{zone_id}/global_schedule"
        )
        data = {
            "modeId": mode_id,
            "schedule": schedule,
            "scheduleName": schedule_name,
            "setInZones": set_in_zones,
        }
        _LOGGER.debug("Setting zone %s global schedule: %s", zone_id, data)
        result = await self.post(path, json.dumps(data))
        _LOGGER.debug(result)
        return result


class TechError(Exception):
    """Raised when a Tech API request results in an error."""

    def __init__(self, status_code: int, status: str) -> None:
        """Initialise an error with the API status code and message.

        Args:
            status_code: HTTP status or API-specific code.
            status: Human-readable reason message from the API.

        """
        self.status_code = status_code
        self.status = status


class TechLoginError(Exception):
    """Raised when a Tech API login attempt fails."""

    def __init__(self, status_code: int, status: str) -> None:
        """Initialize the status code and status of the object.

        Args:
            status_code (int): The status code to be assigned.
            status (str): The status to be assigned.

        """
        self.status_code = status_code
        self.status = status
