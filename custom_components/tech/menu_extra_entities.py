"""Entities for weekly on/off schedules and data tables in a controller menu.

See :mod:`.menu_extras` for how the payload is decoded. Each schedule becomes a
binary sensor that is on while the schedule is, with the whole week in its
attributes and a ``tech.set_weekly_schedule`` action to change days. Each
reading of a data table becomes a sensor.
"""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import assets
from .const import CONTROLLER, UDID, WIDGET_UNITS
from .coordinator import TechConfigEntry, TechCoordinator
from .entity import ReportedEntity, controller_device_info
from .menu_extras import (
    DAY_ID_BY_NAME,
    WEEKDAY_NAMES,
    TableCell,
    WeeklySchedule,
    find_data_tables,
    find_weekly_schedules,
    label_for,
    mask_to_write_payload,
    ranges_to_mask,
    table_cells,
)
from .tech import TechError

_LOGGER = logging.getLogger(__name__)

SERVICE_SET_WEEKLY_SCHEDULE = "set_weekly_schedule"
ATTR_DAYS = "days"
ATTR_PERIODS = "periods"

SET_WEEKLY_SCHEDULE_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Required(ATTR_DAYS): vol.All(
            cv.ensure_list, [vol.In(WEEKDAY_NAMES)], vol.Length(min=1)
        ),
        vol.Required(ATTR_PERIODS): vol.All(cv.ensure_list, [cv.string]),
    }
)


def _menus(coordinator: TechCoordinator) -> dict[str, dict[str, Any]]:
    return (coordinator.data or {}).get("menus") or {}


def _group_label(
    coordinator: TechCoordinator, group_key: str, menus: dict[str, dict[str, Any]]
) -> str:
    group = menus.get(group_key)
    if group is None:
        return f"Menu {group_key}"
    names = assets.build_menu_group_names(menus, coordinator.translations)
    return assets.menu_entity_name(group, names, coordinator.translations)


# ---------------------------------------------------------------------------
# Weekly schedules
# ---------------------------------------------------------------------------


def build_weekly_schedule_entities(
    coordinator: TechCoordinator, config_entry: TechConfigEntry
) -> list[MenuWeeklyScheduleSensor]:
    """Return one binary sensor per weekly schedule in the payload's menus."""
    menus = _menus(coordinator)
    return [
        MenuWeeklyScheduleSensor(
            coordinator, config_entry, key, _group_label(coordinator, key, menus)
        )
        for key in find_weekly_schedules(menus)
    ]


class MenuWeeklyScheduleSensor(
    ReportedEntity, CoordinatorEntity[TechCoordinator], BinarySensorEntity
):
    """A weekly on/off schedule: on while the schedule is."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:calendar-clock"

    def __init__(
        self,
        coordinator: TechCoordinator,
        config_entry: TechConfigEntry,
        group_key: str,
        name: str,
    ) -> None:
        """Bind to the schedule held by the menu group ``group_key``."""
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._udid = config_entry.data[CONTROLLER][UDID]
        self._group_key = group_key
        self._attr_name = name
        self._attr_unique_id = f"{self._udid}_menu_{group_key}_weekly"
        # Masks written by this entity, kept until the controller reports them.
        self._pending: dict[int, int] = {}

    @property
    def source_key(self) -> str:
        """Return the menu group this schedule was built from."""
        return f"menu_{self._group_key}"

    @property
    def device_info(self) -> DeviceInfo:
        """Attach to the controller device."""
        return controller_device_info(self._config_entry)

    def _schedule(self) -> WeeklySchedule | None:
        schedule = find_weekly_schedules(_menus(self.coordinator)).get(self._group_key)
        if schedule is None:
            return None
        for day_id, mask in self._pending.items():
            if day_id in schedule.days:
                key, item_id, _reported = schedule.days[day_id]
                schedule.days[day_id] = (key, item_id, mask)
        return schedule

    @property
    def available(self) -> bool:
        """Return whether the schedule is in the latest payload."""
        return super().available and self._schedule() is not None

    @property
    def is_on(self) -> bool | None:
        """Return whether the schedule is on now."""
        schedule = self._schedule()
        return None if schedule is None else schedule.is_on(dt_util.now())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the week's periods and when the schedule next switches."""
        schedule = self._schedule()
        if schedule is None:
            return {}
        now = dt_util.now()
        upcoming = schedule.next_change(now)
        return {
            **schedule.periods_by_day(),
            "next_change": upcoming.isoformat() if upcoming else None,
            "slot_minutes": 1440 // schedule.slots,
        }

    @callback
    def _handle_coordinator_update(self) -> None:
        """Drop pending writes the controller now reports."""
        schedule = find_weekly_schedules(_menus(self.coordinator)).get(self._group_key)
        if schedule is not None:
            for day_id, mask in list(self._pending.items()):
                if schedule.mask(day_id) == mask:
                    del self._pending[day_id]
        super()._handle_coordinator_update()

    async def async_set_weekly_schedule(
        self, days: list[str], periods: list[str]
    ) -> None:
        """Set ``periods`` as the on periods of each of ``days``.

        An empty ``periods`` switches the days off. Every day is validated
        before anything is written, so a bad period writes nothing.
        """
        schedule = self._schedule()
        if schedule is None:
            raise HomeAssistantError(f"{self.entity_id} is not reported right now")
        try:
            mask = ranges_to_mask(periods, schedule.slots)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        targets = []
        for day in days:
            day_id = DAY_ID_BY_NAME[day]
            if day_id not in schedule.days:
                raise ServiceValidationError(f"{day} is not part of this schedule")
            targets.append((day_id, schedule.days[day_id]))
        for day_id, (_key, item_id, current) in targets:
            if current == mask:
                continue
            try:
                await self.coordinator.api.set_menu_value(
                    self._udid,
                    schedule.menu_type,
                    item_id,
                    mask_to_write_payload(mask, schedule.slots),
                )
            except TechError as err:
                raise HomeAssistantError(
                    f"The controller refused the schedule for day {day_id}: {err}"
                ) from err
            self._pending[day_id] = mask
        self.async_write_ha_state()


# ---------------------------------------------------------------------------
# Data tables
# ---------------------------------------------------------------------------


def build_data_table_entities(
    coordinator: TechCoordinator, config_entry: TechConfigEntry
) -> list[MenuDataTableSensor]:
    """Return one sensor per reading of every data table in the menus."""
    menus = _menus(coordinator)
    get_text = coordinator.translations.get_text
    entities: list[MenuDataTableSensor] = []
    for key, item in find_data_tables(menus).items():
        table_name = _group_label(coordinator, key, menus)
        for cell in table_cells(item):
            label = label_for(cell.label_txt_id, get_text, cell.key)
            entities.append(
                MenuDataTableSensor(
                    coordinator, config_entry, key, cell, f"{table_name} - {label}"
                )
            )
    return entities


class MenuDataTableSensor(
    ReportedEntity, CoordinatorEntity[TechCoordinator], SensorEntity
):
    """One reading of a menu data table: a counter, a monthly total."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: TechCoordinator,
        config_entry: TechConfigEntry,
        menu_key: str,
        cell: TableCell,
        name: str,
    ) -> None:
        """Bind to reading ``cell.key`` of the data table ``menu_key``."""
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._menu_key = menu_key
        self._cell_key = cell.key
        udid = config_entry.data[CONTROLLER][UDID]
        self._attr_unique_id = f"{udid}_menu_{menu_key}_{cell.key}"
        self._attr_name = name
        unit = WIDGET_UNITS.get(cell.unit_code, WIDGET_UNITS[0])
        self._divisor = unit.divisor
        self._attr_native_unit_of_measurement = unit.unit
        self._attr_device_class = unit.device_class
        self._attr_suggested_display_precision = unit.precision
        self._attr_icon = unit.icon
        self._attr_entity_registry_enabled_default = unit.enabled_default
        # A one-row table holds counters ("c" cells): marking energy and hours
        # TOTAL_INCREASING lets them reach the Energy dashboard and keep
        # long-term statistics, and a daily or monthly counter that restarts
        # reads as the reset that class expects. A table with more rows ("r"
        # cells) is a breakdown -- energy per month -- whose rows are fixed
        # figures, not counters: no statistics, and registered disabled so
        # twelve months do not crowd the device page.
        is_counter = cell.key.startswith("c")
        if is_counter and unit.device_class in (
            SensorDeviceClass.ENERGY,
            SensorDeviceClass.DURATION,
        ):
            self._attr_state_class = SensorStateClass.TOTAL_INCREASING
        elif is_counter:
            self._attr_state_class = unit.state_class
        else:
            self._attr_state_class = None
            self._attr_entity_registry_enabled_default = False
        if unit.device_class == SensorDeviceClass.DURATION:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def source_key(self) -> str:
        """Return the menu item this reading belongs to."""
        return f"menu_{self._menu_key}"

    @property
    def device_info(self) -> DeviceInfo:
        """Attach to the controller device."""
        return controller_device_info(self._config_entry)

    def _cell(self) -> TableCell | None:
        item = _menus(self.coordinator).get(self._menu_key)
        if item is None:
            return None
        return next((c for c in table_cells(item) if c.key == self._cell_key), None)

    @property
    def available(self) -> bool:
        """Return whether the reading is in the latest payload."""
        return super().available and self._cell() is not None

    @property
    def native_value(self) -> float | int | None:
        """Return the reading in its unit."""
        cell = self._cell()
        if cell is None:
            return None
        return cell.value if self._divisor == 1 else cell.value / self._divisor
