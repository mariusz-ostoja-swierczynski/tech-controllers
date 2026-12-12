"""The controller's DHW pump signal survives a changing correction widget."""

from __future__ import annotations

from typing import Any

from common import EMPTY_MENU, entry_for
import pytest

from custom_components.tech.const import DHW_PUMP_NAME_FALLBACK
from custom_components.tech.tech import Tech
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

_NEUTRAL_WIDGET = {"type": 0, "txtId": 0, "unit": -1, "value": 0}
_CORRECTION_WIDGET = {"type": 1, "txtId": 575, "unit": 7, "value": -50}
_TANK_WIDGET = {"type": 9, "txtId": 573, "unit": 7, "value": 492}
# Synthetic group label for controllers exposing a menu group instead of a number.
_MENU_TXT_ID = 999_001
_MENU_LABEL = "Pompa CWU"
_MENU_ITEM = {
    "menuType": "MU",
    "type": 0,
    "id": 3203,
    "parentId": 0,
    "access": True,
    "txtId": _MENU_TXT_ID,
    "wikiTxtId": 0,
    "iconId": 10,
    "params": {"description": "Element gruping menu"},
    "duringChange": None,
}


async def _set_up(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    *,
    initial: int,
    widget1: dict[str, Any],
    menu: bool,
    menu_item: dict[str, Any] | None = None,
    catalogue: dict[str, str] | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Set up one synthetic DHW tile and return its entry and mutable params."""
    if catalogue is None:
        catalogue = {str(_MENU_TXT_ID): _MENU_LABEL}
    params = {
        "iconId": 17,
        "statusId": initial,
        "widget1": dict(widget1),
        "widget2": dict(_TANK_WIDGET),
    }
    tile = {
        "id": 42,
        "type": 6,
        "visibility": True,
        "menuId": 3203,
        "params": params,
    }
    # A tile with the same widgets but another menu binding is not the DHW
    # pump, so it must not gain a status entity of its own.
    lookalike_params = {**params, "widget1": dict(_NEUTRAL_WIDGET)}
    lookalike = {
        **tile,
        "id": 43,
        "menuId": 987,
        "params": lookalike_params,
    }

    async def get(_self: Tech, path: str) -> dict[str, Any]:
        if path.startswith("i18n/"):
            return {"status": "success", "data": catalogue}
        if "/menu/" in path:
            if menu and path.rstrip("/").endswith("/MU"):
                return {
                    "status": "success",
                    "data": {"elements": [menu_item or _MENU_ITEM]},
                }
            return EMPTY_MENU
        return {"tiles": [tile, lookalike], "zones": {"elements": []}}

    monkeypatch.setattr(Tech, "get", get)
    entry = entry_for("Synthetic")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, params


def _status_row(hass: HomeAssistant, entry: Any) -> er.RegistryEntry:
    """Return the one status entity the payload produced."""
    registry = er.async_get(hass)
    rows = [
        row
        for row in er.async_entries_for_config_entry(registry, entry.entry_id)
        if row.unique_id.endswith("_tile_status")
    ]
    assert len(rows) == 1
    return rows[0]


@pytest.mark.parametrize(
    ("widget1", "other_widget"),
    [
        (_NEUTRAL_WIDGET, _CORRECTION_WIDGET),
        (_CORRECTION_WIDGET, _NEUTRAL_WIDGET),
    ],
    ids=["neutral-correction", "correction-reading"],
)
@pytest.mark.parametrize("initial", [0, 1])
async def test_dhw_pump_status_is_independent_of_the_correction_widget(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    initial: int,
    widget1: dict[str, Any],
    other_widget: dict[str, Any],
) -> None:
    """Read the status and keep the name whatever slot 1 holds."""
    entry, params = await _set_up(
        hass, monkeypatch, initial=initial, widget1=widget1, menu=True
    )
    row = _status_row(hass, entry)

    assert row.unique_id.endswith("_42_tile_status")
    assert row.entity_id == "binary_sensor.synthetic_pompa_cwu"
    assert row.original_name == _MENU_LABEL
    assert hass.states.get(row.entity_id).state == ("on" if initial else "off")

    params["widget1"] = dict(other_widget)
    params["statusId"] = 1 - initial
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(row.entity_id).state == ("off" if initial else "on")
    assert row.original_name == _MENU_LABEL

    params["statusId"] = 2
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(row.entity_id).state == "unknown"

    params.pop("statusId")
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(row.entity_id).state == "unknown"


async def test_dhw_pump_name_falls_back_without_the_menu(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Name the entity without a menu item rather than falling back to slot 1."""
    entry, _ = await _set_up(
        hass,
        monkeypatch,
        initial=0,
        widget1=_NEUTRAL_WIDGET,
        menu=False,
    )
    row = _status_row(hass, entry)

    assert row.original_name == DHW_PUMP_NAME_FALLBACK
    assert hass.states.get(row.entity_id).state == "off"


@pytest.mark.parametrize(
    ("menu", "pump_label", "expected"),
    [
        (True, "Pompa CWU", "Pompa CWU"),
        (False, "Pompa CWU", "Pompa CWU"),
        (True, None, DHW_PUMP_NAME_FALLBACK),
        (True, "", DHW_PUMP_NAME_FALLBACK),
    ],
    ids=["setpoint", "no-menu", "missing-label", "empty-label"],
)
async def test_dhw_pump_name_with_setpoint_menu(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    menu: bool,
    pump_label: str | None,
    expected: str,
) -> None:
    """The i-3 Plus binds the pump tile to the DHW temperature control."""
    catalogue = {"938": "Temp. zadana CWU"}
    if pump_label is not None:
        catalogue["573"] = pump_label
    entry, _ = await _set_up(
        hass,
        monkeypatch,
        initial=1,
        widget1=_CORRECTION_WIDGET,
        menu=menu,
        menu_item={
            **_MENU_ITEM,
            "type": 1,
            "parentId": 30027,
            "txtId": 938,
            "params": {
                "description": "Number value control",
                "format": 1,
                "value": 550,
                "min": 400,
                "max": 650,
                "default": 500,
                "txtId": 1035,
            },
        },
        catalogue=catalogue,
    )
    assert _status_row(hass, entry).original_name == expected


async def test_dhw_pump_label_precedes_menu_group(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pump's own translation wins over a more general group name."""
    entry, _ = await _set_up(
        hass,
        monkeypatch,
        initial=0,
        widget1=_NEUTRAL_WIDGET,
        menu=True,
        catalogue={"573": "Pompa CWU", str(_MENU_TXT_ID): "CWU"},
    )
    assert _status_row(hass, entry).original_name == "Pompa CWU"
