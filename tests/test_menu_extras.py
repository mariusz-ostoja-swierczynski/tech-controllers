"""Weekly on/off schedules and data tables, decoded from an ST-53.4G menu.

The fixture is the menu a Galmet hot-water heat pump on an ST-53.4G reported
(ids, types and values only; labels and identifiers left out). The expected
periods were checked against the eModul app.
"""

from __future__ import annotations

from datetime import datetime
import importlib.util
import json
from pathlib import Path
import sys

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "tech_menu_extras", _ROOT / "custom_components" / "tech" / "menu_extras.py"
)
assert _spec is not None and _spec.loader is not None
menu_extras = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = menu_extras  # dataclasses resolve their module
_spec.loader.exec_module(menu_extras)


def _menus() -> dict[str, dict]:
    raw = json.loads(
        (_ROOT / "tests" / "fixtures" / "st534g_user" / "menus.json").read_text()
    )
    return {
        f"{tree}_{item['id']}": item
        for tree, payload in raw.items()
        for item in payload["data"]["elements"]
    }


@pytest.mark.parametrize(
    ("mask", "expected"),
    [
        (24638, ["01:00-06:00", "13:00-15:00"]),
        (123006, ["01:00-07:00", "13:00-17:00"]),
        (4071536, ["04:00-07:00", "13:00-14:00", "17:00-22:00"]),
        (3677184, ["10:00-13:00", "19:00-22:00"]),
        (0, []),
        ((1 << 24) - 1, ["00:00-24:00"]),
    ],
)
def test_mask_round_trip(mask: int, expected: list[str]) -> None:
    """A mask decodes to the app's periods and encodes back unchanged."""
    periods = menu_extras.format_ranges(menu_extras.mask_to_ranges(mask))
    assert periods == expected
    assert menu_extras.ranges_to_mask(periods) == mask


@pytest.mark.parametrize(
    "period", ["01:30-03:00", "05:00-04:00", "0100-0300", "25:00-26:00"]
)
def test_ranges_to_mask_refuses_what_cannot_be_stored(period: str) -> None:
    """Off-boundary, reversed, malformed and out-of-range periods are refused."""
    with pytest.raises(ValueError):
        menu_extras.ranges_to_mask([period])


def test_find_weekly_schedules_groups_by_parent() -> None:
    """Three schedules are found; the locked solar placeholder is left out."""
    schedules = menu_extras.find_weekly_schedules(_menus())
    assert set(schedules) == {"MU_30044", "MU_30053", "MU_30067"}
    hot_water = schedules["MU_30044"]
    assert len(hot_water.days) == 7
    assert hot_water.periods_by_day()["monday"] == ["01:00-06:00", "13:00-15:00"]
    assert hot_water.periods_by_day()["sunday"] == ["01:00-07:00", "13:00-17:00"]
    assert hot_water.days[0][0] == "MU_11569"
    assert all(not p for p in schedules["MU_30053"].periods_by_day().values())


def test_is_on_and_next_change() -> None:
    """Sunday 06.12.2026 10:44 is outside the window; it opens at 13:00."""
    hot_water = menu_extras.find_weekly_schedules(_menus())["MU_30044"]
    now = datetime(2026, 12, 6, 10, 44)
    assert hot_water.day_id_for(now) == 0
    assert not hot_water.is_on(now)
    assert hot_water.next_change(now) == datetime(2026, 12, 6, 13, 0)
    assert hot_water.is_on(datetime(2026, 12, 7, 5, 59))
    assert hot_water.next_change(datetime(2026, 12, 7, 5, 0)) == datetime(
        2026, 12, 7, 6, 0
    )


def test_empty_schedule_has_no_next_change() -> None:
    """A schedule that is never on never changes."""
    legionella = menu_extras.find_weekly_schedules(_menus())["MU_30053"]
    assert legionella.next_change(datetime(2026, 12, 6, 10, 0)) is None


def test_data_tables() -> None:
    """Counters give one reading per column; the monthly table one per row."""
    menus = _menus()
    tables = menu_extras.find_data_tables(menus)
    assert set(tables) == {"MU_13084", "MU_13085", "MU_13086"}

    energy = menu_extras.table_cells(tables["MU_13084"])
    assert [(c.key, c.label_txt_id, c.value, c.unit_code) for c in energy] == [
        ("c0", 4686, 181, 36),
        ("c1", 4687, 5201, 36),
        ("c2", 392, 4074, 36),
        ("c3", 665, 210291, 36),
    ]

    monthly = menu_extras.table_cells(tables["MU_13085"])
    assert len(monthly) == 12
    assert (monthly[0].label_txt_id, monthly[0].value) == (1010, 23857)
    assert (monthly[11].label_txt_id, monthly[11].value) == (1021, 23992)

    hours = menu_extras.table_cells(tables["MU_13086"])
    assert [c.label_txt_id for c in hours] == [2584, 1383, 3065, 1042, 575, 1323]
    assert hours[1].value == 5843


def _tiles() -> dict[int, dict]:
    raw = json.loads(
        (_ROOT / "tests" / "fixtures" / "st534g_user" / "module.json").read_text()
    )
    return {tile["id"]: tile for tile in raw["tiles"]}


def test_find_dhw_heat_pump() -> None:
    """The ST-53.4G tank, setpoint, mode and stand-by are found."""
    found = menu_extras.find_dhw_heat_pump(_tiles(), _menus())
    assert found == menu_extras.DhwHeatPump(10546, "MU_10589", "MU_10541", "MU_10544")


def test_find_dhw_heat_pump_ignores_boiler_mode_menus() -> None:
    """A mode menu labelled 820 with other options is not a heat pump."""
    menus = _menus()
    menus["MU_10541"]["params"]["options"] = [{"value": 0}, {"value": 3}]
    assert menu_extras.find_dhw_heat_pump(_tiles(), menus) is None


def test_find_dhw_heat_pump_needs_the_setpoint() -> None:
    """Without the tank setpoint there is no water heater."""
    menus = _menus()
    del menus["MU_10589"]
    assert menu_extras.find_dhw_heat_pump(_tiles(), menus) is None


def test_write_payload_is_a_list_per_slot() -> None:
    """Writes use the web app's list form; 02:00-03:00 is slot 2."""
    mask = menu_extras.ranges_to_mask(["02:00-03:00"])
    assert menu_extras.mask_to_write_payload(mask) == {
        "weekly_on_off": {"values": [0, 0, 1] + [0] * 21}
    }
