"""Read the menu items the generic menu platforms leave out.

Two kinds of menu item carry readings or settings that are not a single value:

* **Weekly on/off control** (item type 13). A schedule is a group of seven
  items, one per weekday (``params.dayId`` 1-6 for Monday-Saturday, 0 for
  Sunday). ``params.noZones`` says how many slots a day has -- 24 on the
  ST-53.4G, one per hour -- and ``params.value`` is a bit mask of the slots that
  are on: bit ``n`` is slot ``n``. The ST-53.4G hot-water schedule, for example,
  answers ``24638`` for a weekday, which is 01:00-06:00 and 13:00-15:00.
* **Data table** (item type 46). ``params.colsDef`` names the columns by text id
  and ``params.rowsData`` holds the rows, each a list of ``{"value", "type"}``
  cells. ``type`` is a value-unit code from the same list the widget tiles use
  (36 is kWh / 100, 3 is hours). A one-row table is a set of counters -- energy
  produced, run hours; a table with more rows uses its first column as the row
  label (``type`` 18, the value being a text id) -- monthly energy.

Nothing here talks to Home Assistant or the API, so it can be tested on its own.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

MENU_ITEM_TYPE_WEEKLY_ON_OFF = 13
MENU_ITEM_TYPE_DATA_TABLE = 46
# A data-table cell whose value is a text id (a row label such as a month).
DATA_TABLE_CELL_TEXT_ID = 18

# ``dayId`` as the controller numbers the days, Monday first.
WEEKDAY_IDS: tuple[int, ...] = (1, 2, 3, 4, 5, 6, 0)
WEEKDAY_NAMES: tuple[str, ...] = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)
DAY_ID_BY_NAME: dict[str, int] = dict(zip(WEEKDAY_NAMES, WEEKDAY_IDS, strict=True))


# ---------------------------------------------------------------------------
# Weekly on/off control
# ---------------------------------------------------------------------------


def slot_minutes(slots: int) -> int:
    """Return how many minutes one slot covers when a day has ``slots`` slots."""
    if slots <= 0 or 1440 % slots:
        raise ValueError(f"unsupported number of slots per day: {slots}")
    return 1440 // slots


def mask_to_ranges(mask: int, slots: int = 24) -> list[tuple[int, int]]:
    """Return the on periods of a day mask as ``(start, end)`` minutes.

    Adjacent slots are merged, so ``0b110`` with 24 slots is ``[(60, 180)]``,
    01:00-03:00. ``end`` is exclusive and may be 1440.
    """
    step = slot_minutes(slots)
    ranges: list[tuple[int, int]] = []
    start: int | None = None
    for slot in range(slots + 1):
        on = slot < slots and bool(mask >> slot & 1)
        if on and start is None:
            start = slot
        elif not on and start is not None:
            ranges.append((start * step, slot * step))
            start = None
    return ranges


def format_minutes(minutes: int) -> str:
    """Return ``minutes`` after midnight as ``HH:MM`` (1440 is ``24:00``)."""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def format_ranges(ranges: Iterable[tuple[int, int]]) -> list[str]:
    """Return periods as ``["01:00-06:00", ...]``."""
    return [f"{format_minutes(a)}-{format_minutes(b)}" for a, b in ranges]


def _parse_time(text: str) -> int:
    hours, _, minutes = text.strip().partition(":")
    value = int(hours) * 60 + int(minutes or 0)
    if not 0 <= value <= 1440:
        raise ValueError(f"time out of range: {text!r}")
    return value


def ranges_to_mask(periods: Iterable[str], slots: int = 24) -> int:
    """Build a day mask from periods written as ``"HH:MM-HH:MM"``.

    A period has to start and end on a slot boundary -- on the hour when a day
    has 24 slots -- because the controller cannot store anything finer; a period
    that does not is refused rather than rounded, so a write never switches on
    more or less than was asked. ``"00:00-24:00"`` is the whole day.

    Raises:
        ValueError: A period is malformed, ends before it starts, or does not
            sit on slot boundaries.

    """
    step = slot_minutes(slots)
    mask = 0
    for period in periods:
        start_text, sep, end_text = period.partition("-")
        if not sep:
            raise ValueError(f"expected HH:MM-HH:MM, got {period!r}")
        start, end = _parse_time(start_text), _parse_time(end_text)
        if end <= start:
            raise ValueError(f"period ends before it starts: {period!r}")
        if start % step or end % step:
            raise ValueError(
                f"period {period!r} must start and end on a {step}-minute boundary"
            )
        for slot in range(start // step, end // step):
            mask |= 1 << slot
    return mask


def mask_to_write_payload(mask: int, slots: int = 24) -> dict[str, Any]:
    """Return the body the eModul API takes to change one day of a schedule.

    Reading a day gives a bit mask (``params.value``), but writing one takes a
    list of 0/1 per slot -- ``{"weekly_on_off": {"values": [0, 0, 1, ...]}}``,
    slot 0 first -- as the eModul web app sends it. ``{"value": mask}`` is
    refused with HTTP 400.
    """
    return {"weekly_on_off": {"values": [mask >> slot & 1 for slot in range(slots)]}}


def mask_is_on(mask: int, when: datetime, slots: int = 24) -> bool:
    """Return whether the slot containing ``when`` is on."""
    slot = (when.hour * 60 + when.minute) // slot_minutes(slots)
    return bool(mask >> slot & 1)


@dataclass
class WeeklySchedule:
    """One weekly on/off schedule: its group and the item of each day."""

    group_key: str
    menu_type: str
    group_id: int
    slots: int
    # dayId -> (menu key, item id, mask)
    days: dict[int, tuple[str, int, int]] = field(default_factory=dict)

    def mask(self, day_id: int) -> int:
        """Return the mask of ``day_id`` (0 when the day is missing)."""
        entry = self.days.get(day_id)
        return entry[2] if entry else 0

    def day_id_for(self, when: datetime) -> int:
        """Return the controller's ``dayId`` for a date."""
        return (when.weekday() + 1) % 7

    def periods_by_day(self) -> dict[str, list[str]]:
        """Return ``{"monday": ["01:00-06:00", ...], ...}``."""
        return {
            name: format_ranges(mask_to_ranges(self.mask(day_id), self.slots))
            for name, day_id in DAY_ID_BY_NAME.items()
        }

    def is_on(self, when: datetime) -> bool:
        """Return whether the schedule is on at ``when``."""
        return mask_is_on(self.mask(self.day_id_for(when)), when, self.slots)

    def next_change(self, when: datetime) -> datetime | None:
        """Return when the schedule next switches, within a week, or ``None``."""
        step = slot_minutes(self.slots)
        current = self.is_on(when)
        start = when.replace(second=0, microsecond=0)
        start = start.replace(minute=start.minute - start.minute % step)
        for offset in range(1, 7 * self.slots + 1):
            probe = start + timedelta(minutes=offset * step)
            if self.is_on(probe) != current:
                return probe
        return None


def find_weekly_schedules(
    menus: Mapping[str, Mapping[str, Any]],
) -> dict[str, WeeklySchedule]:
    """Group the weekly on/off items of a menu by the group that holds them.

    Items the account may not change (``access`` false) and placeholders with a
    negative ``dayId`` are left out, and so is a group that ends up with no day
    at all. The result is keyed by the group's menu key (``MU_30044``).
    """
    schedules: dict[str, WeeklySchedule] = {}
    for key, item in menus.items():
        if item.get("type") != MENU_ITEM_TYPE_WEEKLY_ON_OFF or not item.get("access"):
            continue
        params = item.get("params") or {}
        day_id = params.get("dayId")
        if not isinstance(day_id, int) or day_id not in WEEKDAY_IDS:
            continue
        menu_type = item.get("menuType") or key.split("_", 1)[0]
        group_id = item.get("parentId", 0)
        group_key = f"{menu_type}_{group_id}"
        slots = int(params.get("noZones") or 24)
        try:
            slot_minutes(slots)
        except ValueError:
            continue
        schedule = schedules.setdefault(
            group_key, WeeklySchedule(group_key, menu_type, group_id, slots)
        )
        schedule.days[day_id] = (key, item["id"], int(params.get("value") or 0))
    return schedules


# ---------------------------------------------------------------------------
# Data tables
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TableCell:
    """One reading of a data table, ready to become a sensor."""

    key: str  # stable within the item: "c<col>" or "r<row>"
    label_txt_id: int  # text id naming the reading (0 when unknown)
    value: int
    unit_code: int


def table_cells(item: Mapping[str, Any]) -> list[TableCell]:
    """Return the readings of a data-table item.

    A one-row table gives one reading per column, named by ``colsDef``. A
    table with more rows gives one reading per row, named by its first cell
    when that is a text id, and valued by its last cell.
    """
    params = item.get("params") or {}
    rows = params.get("rowsData") or []
    cols = params.get("colsDef") or []
    cells: list[TableCell] = []
    if len(rows) == 1 and isinstance(rows[0], list):
        for index, cell in enumerate(rows[0]):
            if not isinstance(cell, Mapping) or not isinstance(cell.get("value"), int):
                continue
            label = (
                cols[index] if index < len(cols) and isinstance(cols[index], int) else 0
            )
            cells.append(
                TableCell(f"c{index}", label, cell["value"], int(cell.get("type", 0)))
            )
        return cells
    for index, row in enumerate(rows):
        if not isinstance(row, list) or not row:
            continue
        first, last = row[0], row[-1]
        if not isinstance(last, Mapping) or not isinstance(last.get("value"), int):
            continue
        label = 0
        if (
            len(row) > 1
            and isinstance(first, Mapping)
            and first.get("type") == DATA_TABLE_CELL_TEXT_ID
        ):
            label = int(first.get("value") or 0)
        cells.append(
            TableCell(f"r{index}", label, last["value"], int(last.get("type", 0)))
        )
    return cells


def find_data_tables(
    menus: Mapping[str, Mapping[str, Any]],
) -> dict[str, Mapping[str, Any]]:
    """Return the data-table items the account may read, by menu key."""
    return {
        key: item
        for key, item in menus.items()
        if item.get("type") == MENU_ITEM_TYPE_DATA_TABLE and item.get("access")
    }


def label_for(txt_id: int, get_text: Callable[[int], str], fallback: str) -> str:
    """Return the translated label of ``txt_id``, or ``fallback`` without one."""
    return get_text(txt_id) if txt_id else fallback


# ---------------------------------------------------------------------------
# Hot-water heat pump (ST-53.4G)
# ---------------------------------------------------------------------------

# Labels (txtId) that together identify a hot-water heat pump controller.
DHW_TANK_TEMP_TILE_TXT_ID = 2438  # tile "Tank temp."
DHW_SETPOINT_TXT_ID = 2835  # menu "Tank set. temp."
DHW_MODE_TXT_ID = 820  # menu "Operating modes"
DHW_STANDBY_TXT_ID = 233  # menu "Stand-by"
# Mode option values of the ST-53.4G: Normal (compressor), Party (compressor
# and heater), Legionella, Heater. 820 also labels the mode menu of boiler
# controllers, whose options differ, so the values are part of the match.
DHW_MODE_VALUES = frozenset({1, 2, 5, 10})
MENU_VALUE_TYPES = frozenset({1, 2, 3, 4, 5})
MENU_CHOICE_TYPES = frozenset({11, 111, 112})
MENU_ON_OFF_TYPE = 10


@dataclass(frozen=True)
class DhwHeatPump:
    """Where a hot-water heat pump keeps its tank, setpoint, mode and stand-by."""

    tank_tile_id: int
    setpoint_key: str
    mode_key: str
    standby_key: str | None


def _txt_id(entry: Mapping[str, Any]) -> Any:
    params = entry.get("params")
    if isinstance(params, Mapping) and params.get("txtId") not in (None, 0):
        return params.get("txtId")
    return entry.get("txtId")


def find_dhw_heat_pump(
    tiles: Mapping[Any, Mapping[str, Any]],
    menus: Mapping[str, Mapping[str, Any]],
) -> DhwHeatPump | None:
    """Return the hot-water heat pump a payload describes, or ``None``.

    All three of the tank temperature tile, the tank setpoint and a mode menu
    with exactly the ST-53.4G modes must be there; stand-by is optional.
    """
    tank = next(
        (
            tile.get("id", tile_id)
            for tile_id, tile in tiles.items()
            if tile.get("type") == 1 and _txt_id(tile) == DHW_TANK_TEMP_TILE_TXT_ID
        ),
        None,
    )

    def menu_key(types: frozenset[int], txt_id: int) -> str | None:
        return next(
            (
                key
                for key, item in menus.items()
                if item.get("type") in types
                and item.get("access")
                and item.get("txtId") == txt_id
            ),
            None,
        )

    setpoint = menu_key(MENU_VALUE_TYPES, DHW_SETPOINT_TXT_ID)
    mode = menu_key(MENU_CHOICE_TYPES, DHW_MODE_TXT_ID)
    if tank is None or setpoint is None or mode is None:
        return None
    options = (menus[mode].get("params") or {}).get("options") or []
    values = {o.get("value") for o in options if isinstance(o, Mapping)}
    if not values or not values <= DHW_MODE_VALUES or 1 not in values:
        return None
    standby = menu_key(frozenset({MENU_ON_OFF_TYPE}), DHW_STANDBY_TXT_ID)
    return DhwHeatPump(int(tank), setpoint, mode, standby)
