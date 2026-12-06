"""Water heater entity for hot-water heat pumps (ST-53.4G).

A Galmet hot-water heat pump reports its tank temperature as a tile and keeps
its setpoint, operating mode and stand-by in the user menu, where the generic
platforms already expose them one by one. This platform joins them into one
``water_heater`` entity, so dashboards, voice assistants and HomeKit see a
water heater. It writes through the same menu items, so the number, select and
switch entities stay in step.

Modes: Normal (compressor only) is ``heat_pump``, Party (compressor and heater)
``performance``, Heater ``electric`` and Legionella ``legionella``; stand-by is
``off``.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.water_heater import (
    STATE_ELECTRIC,
    STATE_HEAT_PUMP,
    STATE_PERFORMANCE,
    WaterHeaterEntity,
    WaterHeaterEntityFeature,
)
from homeassistant.const import ATTR_TEMPERATURE, STATE_OFF, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import assets
from .const import CONTROLLER, UDID, VALUE_FORMAT_TENTH
from .coordinator import TechConfigEntry, TechCoordinator
from .entity import ReportedEntity, add_later, controller_device_info
from .menu_extras import DhwHeatPump, find_dhw_heat_pump

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1

STATE_LEGIONELLA = "legionella"
MODE_BY_VALUE: dict[int, str] = {
    1: STATE_HEAT_PUMP,
    5: STATE_PERFORMANCE,
    10: STATE_ELECTRIC,
    2: STATE_LEGIONELLA,
}
VALUE_BY_MODE: dict[str, int] = {mode: value for value, mode in MODE_BY_VALUE.items()}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: TechConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the water heater of a hot-water heat pump controller."""
    coordinator = config_entry.runtime_data

    def _build() -> list[TechDhwWaterHeater]:
        data = coordinator.data or {}
        found = find_dhw_heat_pump(data.get("tiles") or {}, data.get("menus") or {})
        if found is None:
            return []
        return [TechDhwWaterHeater(coordinator, config_entry, found)]

    add_later(config_entry, coordinator, async_add_entities, _build)


class TechDhwWaterHeater(
    ReportedEntity, CoordinatorEntity[TechCoordinator], WaterHeaterEntity
):
    """A hot-water heat pump as one water heater."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_translation_key = "dhw_heat_pump"
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_supported_features = (
        WaterHeaterEntityFeature.TARGET_TEMPERATURE
        | WaterHeaterEntityFeature.OPERATION_MODE
    )

    def __init__(
        self,
        coordinator: TechCoordinator,
        config_entry: TechConfigEntry,
        found: DhwHeatPump,
    ) -> None:
        """Bind to the tile and menu items ``found`` names."""
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._udid = config_entry.data[CONTROLLER][UDID]
        self._found = found
        self._attr_unique_id = f"{self._udid}_dhw_water_heater"
        if found.standby_key is not None:
            self._attr_supported_features |= WaterHeaterEntityFeature.ON_OFF
        # Values written here, shown until the controller reports them.
        self._pending: dict[str, int] = {}
        self._misses: dict[str, int] = {}

    @property
    def source_key(self) -> str:
        """Return the payload entry this entity depends on: the tank tile."""
        return f"tile_{self._found.tank_tile_id}"

    @property
    def device_info(self) -> DeviceInfo:
        """Attach to the controller device."""
        return controller_device_info(self._config_entry)

    # -- payload access ---------------------------------------------------

    def _item(self, key: str | None) -> dict[str, Any] | None:
        if key is None:
            return None
        return ((self.coordinator.data or {}).get("menus") or {}).get(key)

    def _raw(self, key: str | None) -> int | None:
        if key in self._pending:
            return self._pending[key]
        item = self._item(key)
        if item is None:
            return None
        value = (item.get("params") or {}).get("value")
        return value if isinstance(value, int) else None

    def _tenths(self, key: str) -> bool:
        item = self._item(key) or {}
        return (item.get("params") or {}).get("format") == VALUE_FORMAT_TENTH

    def _scale(self, key: str, raw: int | None) -> float | None:
        if raw is None:
            return None
        return raw / 10 if self._tenths(key) else float(raw)

    @property
    def available(self) -> bool:
        """Return whether the tank, setpoint and mode are all reported."""
        return (
            super().available
            and self._item(self._found.setpoint_key) is not None
            and self._item(self._found.mode_key) is not None
        )

    # -- state ------------------------------------------------------------

    @property
    def native_current_temperature(self) -> float | None:
        """Return the tank temperature."""
        tiles = (self.coordinator.data or {}).get("tiles") or {}
        tile = tiles.get(self._found.tank_tile_id) or tiles.get(
            str(self._found.tank_tile_id)
        )
        params = (tile or {}).get("params") or {}
        value = params.get("value")
        if not isinstance(value, int) or params.get("workingStatus") is False:
            return None
        return value / 10

    @property
    def native_target_temperature(self) -> float | None:
        """Return the tank setpoint."""
        key = self._found.setpoint_key
        return self._scale(key, self._raw(key))

    def _limit(self, bound: str, default: float) -> float:
        key = self._found.setpoint_key
        raw = ((self._item(key) or {}).get("params") or {}).get(bound)
        value = self._scale(key, raw)
        return default if value is None else value

    @property
    def min_temp(self) -> float:
        """Return the lowest setpoint the controller accepts."""
        return self._limit("min", 30.0)

    @property
    def max_temp(self) -> float:
        """Return the highest setpoint the controller accepts."""
        return self._limit("max", 65.0)

    @property
    def target_temperature_step(self) -> float:
        """Return the setpoint step."""
        key = self._found.setpoint_key
        jump = ((self._item(key) or {}).get("params") or {}).get("jump") or 1
        return jump / 10 if self._tenths(key) else float(jump)

    @property
    def operation_list(self) -> list[str]:
        """Return the modes the controller offers, and off with stand-by."""
        options = (self._item(self._found.mode_key) or {}).get("params", {}).get(
            "options"
        ) or []
        modes = [
            MODE_BY_VALUE[o["value"]]
            for o in options
            if isinstance(o, dict) and o.get("value") in MODE_BY_VALUE
        ]
        return [STATE_OFF, *modes] if self._found.standby_key else modes

    @property
    def current_operation(self) -> str | None:
        """Return the current mode, or off while the pump stands by."""
        if self._found.standby_key and self._raw(self._found.standby_key) == 1:
            return STATE_OFF
        value = self._raw(self._found.mode_key)
        return MODE_BY_VALUE.get(value) if value is not None else None

    def _handle_coordinator_update(self, *args: Any) -> None:
        """Drop pending writes once the controller reports them.

        A write is kept while the controller reports the item as changing, and
        for a couple of polls after that if it still shows the old value -- a
        poll can land before the cloud has passed the write on. After that the
        controller's value wins: it refused or changed the write.
        """
        for key, value in list(self._pending.items()):
            item = self._item(key)
            if item is None or assets.menu_item_is_settling(item):
                continue
            misses = self._misses.get(key, 0)
            if (item.get("params") or {}).get("value") == value or misses >= 2:
                del self._pending[key]
                self._misses.pop(key, None)
            else:
                self._misses[key] = misses + 1
        self.async_write_ha_state()

    # -- writes -----------------------------------------------------------

    async def _write(self, key: str, value: int) -> None:
        item = self._item(key)
        if item is None:
            raise ServiceValidationError(f"{key} is not reported right now")
        await self.coordinator.api.set_menu_value(
            self._udid, item["menuType"], item["id"], {"value": value}
        )
        self._pending[key] = value
        self._misses.pop(key, None)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set the tank setpoint."""
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return
        key = self._found.setpoint_key
        low, high = self._limit("min", 30.0), self._limit("max", 65.0)
        if not low <= temperature <= high:
            raise ServiceValidationError(f"{temperature} °C is outside {low}-{high} °C")
        raw = round(temperature * 10) if self._tenths(key) else round(temperature)
        await self._write(key, raw)
        self.async_write_ha_state()

    async def async_set_operation_mode(self, operation_mode: str) -> None:
        """Switch mode; ``off`` puts the pump in stand-by."""
        standby = self._found.standby_key
        if operation_mode == STATE_OFF:
            if standby is None:
                raise ServiceValidationError("This controller has no stand-by")
            await self._write(standby, 1)
        else:
            value = VALUE_BY_MODE.get(operation_mode)
            if value is None or operation_mode not in self.operation_list:
                raise ServiceValidationError(f"Unknown mode {operation_mode}")
            if standby is not None and self._raw(standby) == 1:
                await self._write(standby, 0)
            if self._raw(self._found.mode_key) != value:
                await self._write(self._found.mode_key, value)
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Leave stand-by."""
        if self._found.standby_key is not None:
            await self._write(self._found.standby_key, 0)
            self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Enter stand-by."""
        if self._found.standby_key is not None:
            await self._write(self._found.standby_key, 1)
            self.async_write_ha_state()
