"""Tests for the breaker panel layout used by the panel card."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

from aioleviton import Breaker
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.typing import WebSocketGenerator

from homeassistant.components.leviton_load_center.const import CONF_READ_ONLY, DOMAIN
from homeassistant.components.leviton_load_center.coordinator import LevitonData
from homeassistant.components.leviton_load_center.entity import find_device
from homeassistant.components.leviton_load_center.panel_layout import (
    _TRIP_CAUSES,
    _TRIP_STATES,
    _breaker_entry,
    build_all_layouts,
    build_layouts,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)

from .conftest import MOCK_BREAKER_GEN1, MOCK_BREAKER_GEN2, MOCK_PANEL, MOCK_WHEM

SUBPANEL_WHEM = replace(MOCK_WHEM, id="TEST_0000_0002", name="Garage Subpanel")
SUBPANEL_BREAKER = replace(
    MOCK_BREAKER_GEN1,
    id="AABBCCDDEEF3",
    name="Workbench",
    position=1,
    iot_whem_id=SUBPANEL_WHEM.id,
)
LDATA_BREAKER = replace(
    MOCK_BREAKER_GEN2,
    id="AABBCCDDEEF4",
    name="Pool pump",
    position=2,
    iot_whem_id=None,
    residential_breaker_panel_id=MOCK_PANEL.id,
)
LSBMA = replace(MOCK_BREAKER_GEN1, id="LSBMA0000001", model="LSBMA", position=5)


def _data() -> LevitonData:
    """Two LWHEM panels and one LDATA panel in one account."""
    return LevitonData(
        whems={MOCK_WHEM.id: MOCK_WHEM, SUBPANEL_WHEM.id: SUBPANEL_WHEM},
        panels={MOCK_PANEL.id: MOCK_PANEL},
        breakers={
            b.id: b
            for b in (
                MOCK_BREAKER_GEN1,
                MOCK_BREAKER_GEN2,
                SUBPANEL_BREAKER,
                LDATA_BREAKER,
                LSBMA,
            )
        },
    )


def _ids(layout: dict) -> set[str]:
    return {b["id"] for b in layout["breakers"]}


def test_build_layouts_one_per_hub() -> None:
    """Every hub gets its own layout holding only its own breakers."""
    layouts = {layout["hub_id"]: layout for layout in build_layouts(_data())}

    assert set(layouts) == {MOCK_WHEM.id, SUBPANEL_WHEM.id, MOCK_PANEL.id}
    assert _ids(layouts[MOCK_WHEM.id]) == {MOCK_BREAKER_GEN1.id, MOCK_BREAKER_GEN2.id}
    assert _ids(layouts[SUBPANEL_WHEM.id]) == {SUBPANEL_BREAKER.id}
    assert _ids(layouts[MOCK_PANEL.id]) == {LDATA_BREAKER.id}
    assert layouts[MOCK_WHEM.id]["hub_type"] == "whem"
    assert layouts[MOCK_PANEL.id]["hub_type"] == "ldata"
    assert layouts[MOCK_PANEL.id]["size"] == 30


def test_build_layouts_skips_lsbma() -> None:
    """LSBMA CT accessories don't occupy panel slots."""
    for layout in build_layouts(_data()):
        assert LSBMA.id not in _ids(layout)


def test_build_layouts_unnamed_hubs() -> None:
    """Hubs without a name get a readable fallback for the panel tabs."""
    data = LevitonData(
        whems={MOCK_WHEM.id: replace(MOCK_WHEM, name="")},
        panels={MOCK_PANEL.id: replace(MOCK_PANEL, name=None)},
    )
    names = {layout["hub_id"]: layout["name"] for layout in build_layouts(data)}
    assert names == {
        MOCK_WHEM.id: f"LWHEM {MOCK_WHEM.id}",
        MOCK_PANEL.id: f"Panel {MOCK_PANEL.id}",
    }


def test_build_all_layouts_sorted_by_name() -> None:
    """Panels come back in a stable, name-sorted order."""
    layouts = build_all_layouts([_data()])
    assert [layout["name"] for layout in layouts] == [
        "Breaker Panel 1",
        "Garage Subpanel",
        "Main Panel",
    ]


def test_build_all_layouts_merges_accounts() -> None:
    """Panels from several accounts are combined, and a shared hub is listed once."""
    other = LevitonData(
        whems={
            MOCK_WHEM.id: MOCK_WHEM,  # also visible from the first account
            "TEST_0000_0009": replace(MOCK_WHEM, id="TEST_0000_0009", name="Cabin"),
        }
    )
    layouts = build_all_layouts([_data(), other])
    assert [layout["hub_id"] for layout in layouts] == [
        MOCK_PANEL.id,
        "TEST_0000_0009",
        SUBPANEL_WHEM.id,
        MOCK_WHEM.id,
    ]


def test_build_all_layouts_empty() -> None:
    """No accounts means no panels."""
    assert build_all_layouts([]) == []


async def test_ws_subscribe_sends_every_panel(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    mock_websocket: MagicMock,
) -> None:
    """The subscription sends all panels, then follows changes and unloads."""
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{DOMAIN}/subscribe_panel_layout"})
    result = await client.receive_json()
    assert result["success"]

    event = (await client.receive_json())["event"]
    assert [layout["name"] for layout in event] == ["Breaker Panel 1", "Main Panel"]

    # A breaker trips on one panel: the card gets the new state.
    coordinator = mock_config_entry.runtime_data.coordinator
    coordinator.data.breakers[MOCK_BREAKER_GEN2.id] = replace(
        MOCK_BREAKER_GEN2, current_state="GFCIFault"
    )
    coordinator.async_update_listeners()
    event = (await client.receive_json())["event"]
    main = next(layout for layout in event if layout["hub_id"] == MOCK_WHEM.id)
    tripped = next(b for b in main["breakers"] if b["id"] == MOCK_BREAKER_GEN2.id)
    assert tripped["window"] == "tripped"

    # The account is unloaded while the card is open: its panels go away.
    await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    event = (await client.receive_json())["event"]
    assert event == []

    # ...and come back when it is loaded again.
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    event = (await client.receive_json())["event"]
    assert len(event) == 2


async def test_ws_subscribe_follows_device_area(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    mock_websocket: MagicMock,
) -> None:
    """Each panel carries its hub device's area, and moving it re-sends."""
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{DOMAIN}/subscribe_panel_layout"})
    assert (await client.receive_json())["success"]
    event = (await client.receive_json())["event"]
    assert all(layout["area_id"] is None for layout in event)

    area = ar.async_get(hass).async_create("Utility Room")
    registry = dr.async_get(hass)
    device = find_device(registry, MOCK_WHEM.id, mock_config_entry.entry_id)
    assert device is not None
    registry.async_update_device(device.id, area_id=area.id)
    await hass.async_block_till_done()

    event = (await client.receive_json())["event"]
    areas = {layout["hub_id"]: layout["area_id"] for layout in event}
    assert areas[MOCK_WHEM.id] == area.id
    assert areas[MOCK_PANEL.id] is None


@pytest.mark.parametrize(
    ("model", "protection", "indicators"),
    [
        ("LB220-0ST", "none", ["off"]),
        ("LB120-GST", "gfci", ["gf", "off"]),
        ("LB120-EST", "gfci", ["gf", "off"]),
        ("LB115-AST", "afci", ["af", "off"]),
        ("LB115-DST", "dual", ["af", "gf", "off"]),
        ("LB115-ST", "none", ["off"]),
    ],
)
def test_protection_from_catalog_number(
    model: str, protection: str, indicators: list[str]
) -> None:
    """Real Gen 2 catalog numbers map to the right indicator lights."""
    breaker = replace(
        MOCK_BREAKER_GEN2,
        model=model,
        firmware_version_gfci=None,
        firmware_version_afci=None,
    )
    entry = _breaker_entry(breaker)
    assert entry["protection"] == protection
    assert entry["indicators"] == indicators


def test_protection_gen1_catalog_number() -> None:
    """Gen 1 catalog numbers have no T and no OFF light."""
    breaker = replace(
        MOCK_BREAKER_GEN1,
        model="LB115-DS",
        firmware_version_gfci=None,
        firmware_version_afci=None,
    )
    assert _breaker_entry(breaker)["indicators"] == ["af", "gf"]


@pytest.mark.parametrize(
    ("breaker", "changes", "status", "cause"),
    [
        (MOCK_BREAKER_GEN2, {}, "on", None),
        (MOCK_BREAKER_GEN2, {"remote_state": ""}, "on", None),
        (MOCK_BREAKER_GEN2, {"remote_state": "RemoteOFF"}, "remote_off", None),
        (MOCK_BREAKER_GEN2, {"remote_state": "RemotePENDINGOFF"}, "unknown", None),
        (MOCK_BREAKER_GEN2, {"current_state": "UpstreamFault"}, "unknown", None),
        (MOCK_BREAKER_GEN2, {"current_state": None}, "unknown", None),
        (MOCK_BREAKER_GEN2, {"current_state": "ManualOFF"}, "off", None),
        (MOCK_BREAKER_GEN2, {"current_state": "NotCommunicating"}, "offline", None),
        # A trip outranks a remote shut-off: it needs a physical reset either way.
        (
            MOCK_BREAKER_GEN2,
            {"current_state": "GFCIFault", "remote_state": "RemoteOFF"},
            "tripped",
            "gfci",
        ),
        (
            MOCK_BREAKER_GEN2,
            {"poles": 2, "current_state_2": "ShortCircuitTrip"},
            "tripped",
            "short_circuit",
        ),
        (MOCK_BREAKER_GEN1, {}, "on", None),
        (MOCK_BREAKER_GEN1, {"current_state": "SoftwareTrip"}, "tripped", "remote"),
        (MOCK_BREAKER_GEN1, {"model": "NONE-1"}, None, None),
    ],
)
def test_breaker_status(
    breaker: Breaker, changes: dict, status: str | None, cause: str | None
) -> None:
    """The dialog status and trip cause follow the breaker's reported state."""
    entry = _breaker_entry(replace(breaker, **changes))
    assert entry["status"] == status
    assert entry["trip_cause"] == cause
    assert (entry["window"] == "tripped") == (status == "tripped")


def test_every_trip_state_has_a_cause() -> None:
    """No trip state is left for the card to report without a reason."""
    assert set(_TRIP_CAUSES) == set(_TRIP_STATES)


def test_breaker_status_hub_offline() -> None:
    """Breakers on an unreachable hub can't be operated."""
    data = _data()
    data.whems[MOCK_WHEM.id] = replace(MOCK_WHEM, connected=False)
    layout = next(x for x in build_layouts(data) if x["hub_id"] == MOCK_WHEM.id)
    assert {b["status"] for b in layout["breakers"]} == {"offline"}


@pytest.mark.parametrize("mode", ["normal", "read_only", "disabled"])
async def test_ws_breaker_controls(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    mock_websocket: MagicMock,
    *,
    mode: str,
) -> None:
    """Breakers name their control entity, unless control is turned off."""
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    prefix = mock_config_entry.unique_id
    switch = registry.async_get_entity_id(
        "switch", DOMAIN, f"{prefix}_{MOCK_BREAKER_GEN2.id}_breaker"
    )
    button = registry.async_get_entity_id(
        "button", DOMAIN, f"{prefix}_{MOCK_BREAKER_GEN1.id}_trip"
    )
    assert switch
    assert button

    if mode == "read_only":
        hass.config_entries.async_update_entry(
            mock_config_entry, options={CONF_READ_ONLY: True}
        )
    elif mode == "disabled":
        for entity_id in (switch, button):
            registry.async_update_entity(
                entity_id, disabled_by=er.RegistryEntryDisabler.USER
            )
    await hass.async_block_till_done()

    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{DOMAIN}/subscribe_panel_layout"})
    assert (await client.receive_json())["success"]
    event = (await client.receive_json())["event"]
    controls = {b["id"]: b["control"] for layout in event for b in layout["breakers"]}
    normal = mode == "normal"
    assert controls[MOCK_BREAKER_GEN2.id] == (switch if normal else None)
    assert controls[MOCK_BREAKER_GEN1.id] == (button if normal else None)
