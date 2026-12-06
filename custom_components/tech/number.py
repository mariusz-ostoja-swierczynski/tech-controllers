"""Platform for number entities backed by Tech menu parameters."""

import logging
from typing import Any

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import EntityCategory, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import ChildDeviceInfo, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import assets
from .const import (
    CONTROLLER,
    DOMAIN,
    MANUFACTURER,
    MENU_DEPTH_DEFAULT_ENABLED_LIMIT,
    MENU_DEPTH_REGISTRATION_LIMIT,
    MENU_ITEM_TYPE_UNIVERSAL_VALUE,
    MENU_ITEM_TYPE_VALUE,
    MENU_TEMPERATURE_TXT_IDS,
    UDID,
    VALUE_FORMAT_TENTH,
)
from .coordinator import TechConfigEntry, TechCoordinator
from .entity import ReportedEntity, add_later
from .zone_constant_duration import ZoneConstantDurationNumber

_LOGGER = logging.getLogger(__name__)

# All the entities of one controller write to the same cloud account, so this
# platform serialises their calls instead of letting a scene fire them all at
# once. Home Assistant reads PARALLEL_UPDATES from the platform module.
PARALLEL_UPDATES = 1

_EDITABLE_TYPES = MENU_ITEM_TYPE_VALUE | {MENU_ITEM_TYPE_UNIVERSAL_VALUE}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: TechConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Tech number entities from menu parameters.

    Args:
        hass: Home Assistant instance.
        config_entry: Integration entry containing controller data.
        async_add_entities: Callback to register entities with Home Assistant.

    """
    controller = config_entry.data[CONTROLLER]
    coordinator: TechCoordinator = config_entry.runtime_data
    controller_udid = controller[UDID]

    menus = await coordinator.api.get_module_menus(controller_udid)
    zones = await coordinator.api.get_module_zones(controller_udid)
    ctx = assets.build_menu_context(menus, zones, coordinator.translations)
    zone_names = assets.build_zone_names(zones)

    entities: list[MenuNumberEntity] = []
    for key, item in menus.items():
        item_type = item.get("type")
        if item_type not in _EDITABLE_TYPES:
            continue
        if not item.get("access", False):
            continue
        # Skip items deeper than the registration limit -- L-12 has 1100+
        # numeric items, mostly deeply nested per-zone configuration.
        if ctx.depths[key] > MENU_DEPTH_REGISTRATION_LIMIT:
            continue
        entities.append(
            MenuNumberEntity(
                item,
                key,
                coordinator,
                config_entry,
                ctx.group_names,
                depth=ctx.depths[key],
                zone_id=ctx.zone_assignments.get(key),
                zone_names=zone_names,
            )
        )

    async_add_entities(entities, True)

    def _build_zone_durations() -> list[ZoneConstantDurationNumber]:
        schedules = (coordinator.data or {}).get("schedules")
        if not isinstance(schedules, dict) or not schedules.get("supported"):
            return []
        schedule_zones = schedules.get("zones")
        if not isinstance(schedule_zones, dict):
            return []
        zones = assets.zone_payloads(coordinator.data.get("zones"))
        return [
            ZoneConstantDurationNumber(zone, coordinator, config_entry)
            for zone_id, zone in zones.items()
            if zone_id in schedule_zones
        ]

    add_later(config_entry, coordinator, async_add_entities, _build_zone_durations)


class MenuNumberEntity(
    ReportedEntity, CoordinatorEntity[TechCoordinator], NumberEntity
):
    """A numeric menu parameter exposed as a Home Assistant number entity."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        item: dict[str, Any],
        menu_key: str,
        coordinator: TechCoordinator,
        config_entry: TechConfigEntry,
        group_names: dict[tuple[str, int], str],
        depth: int = 0,
        zone_id: int | None = None,
        zone_names: dict[int, str] | None = None,
    ) -> None:
        """Initialise a menu number entity.

        Args:
            item: Menu item payload returned by the Tech API.
            menu_key: Unique key identifying this menu item (e.g. ``MU_2089``).
            coordinator: Shared Tech data coordinator instance.
            config_entry: Config entry that owns the coordinator.
            group_names: Mapping of ``(menu_type, group_id)`` to group label.
            depth: Nesting depth of this item in the Tech menu tree
                (0 = top-level). Drives ``entity_registry_enabled_default``.
            zone_id: Optional zone ID to associate this entity with a zone device.
            zone_names: Mapping of zone ID to zone device name, used to name
                the zone device when ``zone_id`` is set.

        """
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._coordinator = coordinator
        self._udid = config_entry.data[CONTROLLER][UDID]
        self._menu_key = menu_key
        self._item_id = item["id"]
        self._menu_type = item["menuType"]
        self._unique_id = f"{self._udid}_menu_{menu_key}"
        self.manufacturer = MANUFACTURER
        self._zone_id = zone_id
        # Explicit zone device name -- without it the device registry falls back
        # to the config entry title and changes composed entity names; see
        # https://developers.home-assistant.io/blog/2026/08/24/device-registry-follow-up-changes
        # (core PR #179397).
        self._zone_name = assets.resolve_zone_device_name(
            zone_names, zone_id, config_entry.title
        )

        params = item.get("params", {})
        self._format = params.get("format", 1)

        self._attr_mode = NumberMode.BOX
        if item.get("txtId") in MENU_TEMPERATURE_TXT_IDS:
            self._attr_device_class = NumberDeviceClass.TEMPERATURE
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

        # ``_attr_has_entity_name = True`` lets HA prepend the device name; the
        # entity name itself is the menu label only.
        self._name = assets.menu_entity_name(
            item, group_names, coordinator.translations
        )

        self._disabled = depth > MENU_DEPTH_DEFAULT_ENABLED_LIMIT

        self._update_from_item(item)

    @property
    def unique_id(self) -> str:
        """Return a unique ID."""
        return self._unique_id

    @property
    def name(self) -> str:
        """Return the display name of this entity."""
        return self._name

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Return whether the entity should be enabled by default."""
        return not self._disabled

    @property
    def source_key(self) -> str:
        """Return the menu item this entity was built from."""
        return f"menu_{self._menu_key}"

    @property
    def device_info(self) -> ChildDeviceInfo | DeviceInfo | None:
        """Return the zone child device or the controller device."""
        if self._zone_id is not None:
            return ChildDeviceInfo(
                identifiers={(DOMAIN, f"{self._udid}_{self._zone_id}")},
                name=self._zone_name,
                parent_device_id=assets.parent_controller(self.coordinator),
            )
        return DeviceInfo(
            identifiers={(DOMAIN, self._udid)},
            name=self._config_entry.title,
            model=assets.controller_model(self._config_entry),
            sw_version=assets.controller_firmware(self._config_entry),
            manufacturer=self.manufacturer,
        )

    def _update_from_item(self, item: dict[str, Any]) -> None:
        """Refresh entity properties from a menu item payload.

        Args:
            item: Menu item dictionary with the most recent values.

        """
        params = item.get("params", {})
        self._format = params.get("format", 1)
        raw_value = params.get("value", 0)
        raw_min = params.get("min", 0)
        raw_max = params.get("max", 100)
        step = params.get("jump", 1)

        if self._format == VALUE_FORMAT_TENTH:
            self._attr_native_value = raw_value / 10.0
            self._attr_native_min_value = raw_min / 10.0
            self._attr_native_max_value = raw_max / 10.0
            self._attr_native_step = step / 10.0
        else:
            self._attr_native_value = float(raw_value)
            self._attr_native_min_value = float(raw_min)
            self._attr_native_max_value = float(raw_max)
            self._attr_native_step = float(step)

    async def async_set_native_value(self, value: float) -> None:
        """Set the menu parameter to the requested value.

        Update local state optimistically after the API call returns success
        so HA reflects the change immediately. We deliberately do NOT request
        an immediate coordinator refresh here -- the eModul API has a
        ``duringChange: "t"`` window during which it still reports the old
        value, so an immediate refresh would clobber the optimistic state.
        The regular 60 s polling cadence reconciles eventually; if the
        controller rejected the change the entity will revert by then.
        """
        if self._format == VALUE_FORMAT_TENTH:
            api_value = int(value * 10)
        else:
            api_value = int(value)

        await self.coordinator.api.set_menu_value(
            self._udid, self._menu_type, self._item_id, {"value": api_value}
        )
        self._attr_native_value = value
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self, *args: Any) -> None:
        """Handle updated data from the coordinator."""
        menus = self._coordinator.data.get("menus", {})
        item = menus.get(self._menu_key)
        if item and not assets.menu_item_is_settling(item):
            self._update_from_item(item)
        elif item:
            _LOGGER.debug(
                "Menu item %s is duringChange; keeping the optimistic state",
                self._menu_key,
            )
        self.async_write_ha_state()
