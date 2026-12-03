"""Read-only heating curves reported by controller menus."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import assets
from .const import CONTROLLER, MENU_TYPE_INSTALLER, MENU_TYPE_USER, UDID
from .coordinator import TechConfigEntry, TechCoordinator
from .entity import ReportedEntity, controller_device_info

WEATHER_CURVE_TYPE = 30
OUTDOOR_POINTS = {-20, -10, 0, 10}


def weather_curve_menu(menus: dict[str, dict[str, Any]]) -> str:
    """Prefer known user-menu curves, even if the latest poll omits them.

    Some controllers mirror curves in both menus with different item IDs.
    Consulting the accumulated menu cache prevents a missing user-menu
    response from registering a second set of entities.
    """
    return (
        MENU_TYPE_USER
        if any(
            item.get("type") == WEATHER_CURVE_TYPE
            and item.get("menuType") == MENU_TYPE_USER
            for item in menus.values()
        )
        else MENU_TYPE_INSTALLER
    )


def weather_curve_name(
    item: dict[str, Any],
    menus: dict[str, dict[str, Any]],
    group_names: dict[tuple[str, int], str],
    translations: assets.Translations,
) -> str:
    """Include the valve group above the weather-control group when present."""
    menu_type = item["menuType"]
    parent_id = item.get("parentId")
    parent = menus.get(f"{menu_type}_{parent_id}", {})
    valve_id = parent.get("parentId")
    valve_name = group_names.get((menu_type, valve_id), "") if valve_id else ""
    prefix = f"{valve_name} - " if valve_name else ""
    return assets.menu_entity_name(item, group_names, translations, prefix)


def weather_curve(item: dict[str, Any]) -> dict[str, Any] | None:
    """Decode the four degree-Celsius points of the observed menu format."""
    if (
        item.get("type") != WEATHER_CURVE_TYPE
        or item.get("menuType") not in (MENU_TYPE_USER, MENU_TYPE_INSTALLER)
        or item.get("access") is not True
    ):
        return None
    change = item.get("duringChange")
    if change is not None and change is not False and change != "f":
        return None
    params = item.get("params")
    if not isinstance(params, dict):
        return None
    low, high, points = params.get("min"), params.get("max"), params.get("points")
    if (
        type(low) is not int
        or type(high) is not int
        or low > high
        # The ST-491 and ST-581 report zero bounds for unused valves.
        or low == high == 0
        or not isinstance(points, list)
        or len(points) != len(OUTDOOR_POINTS)
    ):
        return None

    targets = {}
    for point in points:
        if not isinstance(point, dict):
            return None
        outdoor, target = point.get("position"), point.get("value")
        if (
            type(outdoor) is not int
            or outdoor not in OUTDOOR_POINTS
            or outdoor in targets
            or type(target) is not int
            or not low <= target <= high
        ):
            return None
        targets[outdoor] = target
    return {
        "points": [
            {"outdoor_temperature": outdoor, "target_temperature": targets[outdoor]}
            for outdoor in sorted(targets)
        ],
        "minimum_target_temperature": low,
        "maximum_target_temperature": high,
    }


class WeatherCurveSensor(
    ReportedEntity, CoordinatorEntity[TechCoordinator], SensorEntity
):
    """Expose the configured points from the latest menu payload."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:chart-line"

    def __init__(
        self, coordinator: TechCoordinator, entry: TechConfigEntry, key: str, name: str
    ) -> None:
        """Associate the curve with its existing menu source."""
        super().__init__(coordinator)
        self._entry = entry
        self._key = key
        self._attr_name = name
        self._attr_unique_id = (
            f"{entry.data[CONTROLLER][UDID]}_menu_{key}_weather_curve"
        )

    @property
    def source_key(self) -> str:
        """Use the menu item for its existing removal and restoration lifecycle."""
        return f"menu_{self._key}"

    @property
    def device_info(self) -> DeviceInfo:
        """Attach to the existing controller device."""
        return controller_device_info(self._entry)

    def _curve(self) -> dict[str, Any] | None:
        """Decode only a currently reported curve from the preferred menu."""
        data = self.coordinator.data
        if self._key not in data["reported"]["menus"]:
            return None
        menus = data["menus"]
        item = menus[self._key]
        if (
            item.get("menuType") == MENU_TYPE_INSTALLER
            and weather_curve_menu(menus) != MENU_TYPE_INSTALLER
        ):
            return None
        return weather_curve(item)

    @property
    def available(self) -> bool:
        """Require a valid, current and settled curve."""
        return super().available and self._curve() is not None

    @property
    def native_value(self) -> int | None:
        """Return the number of configured points."""
        curve = self._curve()
        return len(curve["points"]) if curve else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Report points and target bounds in Celsius."""
        return self._curve()
