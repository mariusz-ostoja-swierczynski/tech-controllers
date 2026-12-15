"""A menu tree that once comes back without elements keeps its entities.

eModul sometimes answers a tree that normally has elements with no elements at
all, most often while the service itself is struggling. Such a tree has to keep
its last items, and be asked again on the next poll. Skipping it for an hour
leaves its items unreported for longer than the removal threshold, and every
entity built from it is removed: on an ST-53.4G that took the operating-mode
select, the setpoint and every switch with it.

The client is loaded on its own, with aiohttp stubbed, so the test runs without
Home Assistant.
"""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import sys
import types
from unittest.mock import MagicMock

_ROOT = Path(__file__).resolve().parent.parent
_PKG_DIR = _ROOT / "custom_components" / "tech"
_PKG = "tech_client_only"


class _Anything(types.ModuleType):
    """A stand-in module whose every attribute is a harmless placeholder."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return MagicMock(name=name)


def _stub_home_assistant():
    """Give const.py the names it imports when Home Assistant is absent."""
    if importlib.util.find_spec("homeassistant") is None:
        for name in (
            "homeassistant",
            "homeassistant.components",
            "homeassistant.components.sensor",
            "homeassistant.components.sensor.const",
            "homeassistant.const",
        ):
            sys.modules.setdefault(name, _Anything(name))


def _load_client():
    _stub_home_assistant()
    if "aiohttp" not in sys.modules:
        aiohttp = types.ModuleType("aiohttp")

        class ClientError(Exception):
            pass

        class ClientTimeout:
            def __init__(self, *args, **kwargs):
                pass

        aiohttp.ClientError = ClientError
        aiohttp.ClientTimeout = ClientTimeout
        sys.modules["aiohttp"] = aiohttp

    package = types.ModuleType(_PKG)
    package.__path__ = [str(_PKG_DIR)]
    sys.modules[_PKG] = package
    for name in ("const", "schedules", "tech"):
        spec = importlib.util.spec_from_file_location(
            f"{_PKG}.{name}", _PKG_DIR / f"{name}.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
    return sys.modules[f"{_PKG}.tech"]


tech = _load_client()

_MU_ELEMENTS = [
    {"id": 1, "type": 2, "access": True, "params": {"value": 1}},
    {"id": 2, "type": 7, "access": True, "params": {"value": 40}},
]


class _Client(tech.Tech):
    """The client with ``get`` answered from a script instead of the API."""

    def __init__(self, answers):
        self.user_id = "user"
        self.menu_state = {}
        self.menu_code_rejections = set()
        self._answers = answers
        self.asked = []

    async def get(self, path):
        menu_type = path.rstrip("/").rsplit("/", 1)[-1]
        self.asked.append(menu_type)
        answer = self._answers.get(menu_type)
        if callable(answer):
            return answer()
        return answer or {"data": {}}


def _fetch(client):
    return asyncio.run(client._fetch_menu_data("udid"))


def test_a_tree_that_answered_before_keeps_its_items_through_an_empty_answer():
    """An empty answer keeps the last items, and the tree is asked again."""
    answers = {"MU": {"data": {"elements": _MU_ELEMENTS}}}
    client = _Client(answers)
    assert set(_fetch(client)) == {"MU_1", "MU_2"}

    answers["MU"] = {"data": {}, "message": "temporarily unavailable"}
    items = _fetch(client)
    assert set(items) == {"MU_1", "MU_2"}
    assert client.menu_state["udid"]["fetch_failed"] is True
    assert "MU" not in client.menu_state["udid"]["refused"]

    # Asked again on the very next fetch rather than an hour later.
    client.asked.clear()
    answers["MU"] = {"data": {"elements": _MU_ELEMENTS}}
    assert set(_fetch(client)) == {"MU_1", "MU_2"}
    assert "MU" in client.asked


def test_a_tree_that_never_answered_is_still_left_alone_for_an_hour():
    """A tree with no elements from the start keeps its hour-long back-off."""
    client = _Client({"MU": {"data": {"elements": _MU_ELEMENTS}}})
    assert set(_fetch(client)) == {"MU_1", "MU_2"}
    assert "MP" in client.menu_state["udid"]["refused"]

    client.asked.clear()
    _fetch(client)
    assert "MP" not in client.asked
