"""Tests for keeping data fresh when the push stream stalls."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import time
from unittest.mock import AsyncMock, MagicMock, patch

from aioleviton import LevitonConnectionError
import pytest

from homeassistant.components.leviton_load_center.const import (
    MEASUREMENT_TIMEOUT,
    STALL_RECONNECT_COOLDOWN,
    STATE_MANUAL_ON,
    STATE_SOFTWARE_TRIP,
    UPDATE_INTERVAL,
    UPDATE_INTERVAL_LDATA,
)
from homeassistant.components.leviton_load_center.coordinator import (
    LevitonCoordinator,
    LevitonData,
)
from homeassistant.helpers.update_coordinator import UpdateFailed

from .conftest import MOCK_BREAKER_GEN1, MOCK_CT, MOCK_PANEL, MOCK_WHEM

PANEL_BREAKER = replace(
    MOCK_BREAKER_GEN1,
    iot_whem_id=None,
    residential_breaker_panel_id=MOCK_PANEL.id,
    power=639,
)
STATUS_MESSAGE = {
    "modelName": "ResidentialBreakerPanel",
    "modelId": MOCK_PANEL.id,
    "data": {
        "id": MOCK_PANEL.id,
        "online": "2026-02-15T23:22:12.000Z",
        "offline": None,
        "lastUpdated": "2026-02-15T23:22:12.000Z",
    },
}


def _breaker_message(**fields) -> dict:
    """Build a panel notification that carries one breaker."""
    return {
        "modelName": "ResidentialBreakerPanel",
        "modelId": MOCK_PANEL.id,
        "data": {"ResidentialBreaker": [{"id": PANEL_BREAKER.id, **fields}]},
    }


def _age_measurements(coordinator: LevitonCoordinator) -> None:
    """Make every hub look like it stopped pushing readings."""
    old = time.monotonic() - MEASUREMENT_TIMEOUT - 1
    data = coordinator.data
    coordinator.ws_manager._last_measurement = dict.fromkeys(
        (*data.whems, *data.panels), old
    )


@pytest.fixture
def ldata(hass, mock_client) -> LevitonCoordinator:
    """Return a coordinator for one LDATA panel with the WS up."""
    coordinator = LevitonCoordinator(hass, MagicMock(), mock_client)
    coordinator.data = LevitonData(
        panels={MOCK_PANEL.id: deepcopy(MOCK_PANEL)},
        breakers={PANEL_BREAKER.id: deepcopy(PANEL_BREAKER)},
    )
    coordinator.ws_manager.ws = MagicMock(disconnect=AsyncMock())
    coordinator.ws_manager._force_reconnect = AsyncMock()
    mock_client.get_panel.side_effect = lambda _: deepcopy(MOCK_PANEL)
    mock_client.get_panel_breakers.return_value = [deepcopy(PANEL_BREAKER)]
    return coordinator


@pytest.fixture
def lwhem(hass, mock_client) -> LevitonCoordinator:
    """Return a coordinator for one LWHEM hub with the WS up."""
    coordinator = LevitonCoordinator(hass, MagicMock(), mock_client)
    coordinator.data = LevitonData(
        whems={MOCK_WHEM.id: deepcopy(MOCK_WHEM)},
        breakers={MOCK_BREAKER_GEN1.id: deepcopy(MOCK_BREAKER_GEN1)},
        cts={str(MOCK_CT.id): deepcopy(MOCK_CT)},
    )
    coordinator.ws_manager.ws = MagicMock(disconnect=AsyncMock())
    coordinator.ws_manager._force_reconnect = AsyncMock()
    mock_client.get_whem_breakers.return_value = [deepcopy(MOCK_BREAKER_GEN1)]
    mock_client.get_cts.return_value = [deepcopy(MOCK_CT)]
    return coordinator


# --- Poll timer ---


async def test_status_messages_do_not_starve_poll(
    hass, mock_client, mock_config_entry
) -> None:
    """Test polls still run when messages arrive faster than the interval."""
    mock_client.get_whems.return_value = []
    mock_client.get_panels.return_value = [deepcopy(MOCK_PANEL)]
    mock_client.get_panel.side_effect = lambda _: deepcopy(MOCK_PANEL)
    mock_client.get_panel_breakers.side_effect = lambda _: [deepcopy(PANEL_BREAKER)]
    with patch(
        "homeassistant.components.leviton_load_center.coordinator.asyncio.sleep",
        AsyncMock(),
    ):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()

    coordinator = mock_config_entry.runtime_data.coordinator
    assert coordinator.data.breakers[PANEL_BREAKER.id].power == 639
    # The load drops, but no reading is pushed
    dropped = replace(PANEL_BREAKER, power=0)
    mock_client.get_panel_breakers.side_effect = lambda _: [deepcopy(dropped)]
    coordinator.update_interval = timedelta(seconds=1)
    coordinator._schedule_refresh()

    # Home Assistant rounds the schedule by up to a second
    for _ in range(25):
        coordinator.ws_manager._handle_ws_notification(deepcopy(STATUS_MESSAGE))
        await asyncio.sleep(0.1)

    assert coordinator.data.breakers[PANEL_BREAKER.id].power == 0


async def test_push_after_failed_poll_restores_availability(ldata) -> None:
    """Test a push marks entities available again after a failed poll."""
    ldata.last_update_success = False
    ldata.ws_manager._handle_ws_notification(deepcopy(STATUS_MESSAGE))
    assert ldata.last_update_success is True


@pytest.mark.parametrize(
    ("panels", "interval"),
    [([], UPDATE_INTERVAL), ([MOCK_PANEL], UPDATE_INTERVAL_LDATA)],
)
async def test_poll_interval(
    hass, mock_client, mock_config_entry, panels, interval
) -> None:
    """Test accounts with an LDATA panel are polled more often."""
    mock_client.get_panels.return_value = deepcopy(panels)
    with patch(
        "homeassistant.components.leviton_load_center.coordinator.asyncio.sleep",
        AsyncMock(),
    ):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
    assert mock_config_entry.runtime_data.coordinator.update_interval == interval


async def test_poll_error_tolerated_while_ws_up(ldata, mock_client, caplog) -> None:
    """Test failed polls keep pushed data, and warn once when they persist."""
    mock_client.get_panel.side_effect = LevitonConnectionError("down")
    for _ in range(5):
        assert await ldata._async_update_data() is ldata.data
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1

    ldata.ws_manager.ws = None
    with (
        patch(
            "homeassistant.components.leviton_load_center.coordinator.asyncio.sleep",
            AsyncMock(),
        ),
        pytest.raises(UpdateFailed),
    ):
        await ldata._async_update_data()


# --- Energy ---


async def test_repeated_deltas_do_not_inflate_energy(ldata, mock_client) -> None:
    """Test polling the same period delta leaves the lifetime total alone."""
    await ldata.energy.correct_energy_values(ldata.data)
    for _ in range(5):
        mock_client.get_panel_breakers.return_value = [
            replace(PANEL_BREAKER, energy_consumption=0.5)
        ]
        await ldata._async_update_data()
    breaker = ldata.data.breakers[PANEL_BREAKER.id]
    assert breaker.energy_consumption == PANEL_BREAKER.energy_consumption

    # A real lifetime increase still registers
    mock_client.get_panel_breakers.return_value = [
        replace(PANEL_BREAKER, energy_consumption=3410.0)
    ]
    await ldata._async_update_data()
    assert ldata.data.breakers[PANEL_BREAKER.id].energy_consumption == 3410.0


async def test_delta_keeps_total_pushed_since_last_poll(ldata, mock_client) -> None:
    """Test a delta doesn't roll the total back to the last saved value."""
    await ldata.energy.correct_energy_values(ldata.data)
    ldata.data.breakers[PANEL_BREAKER.id].energy_consumption = 3405.0
    mock_client.get_panel_breakers.return_value = [
        replace(PANEL_BREAKER, energy_consumption=0.5)
    ]
    await ldata._async_update_data()
    assert ldata.data.breakers[PANEL_BREAKER.id].energy_consumption == 3405.0


async def test_delta_discarded_using_saved_total(ldata) -> None:
    """Test a delta for a breaker with no earlier reading uses the saved total."""
    await ldata.energy.correct_energy_values(ldata.data)
    ldata.data.breakers[PANEL_BREAKER.id].energy_consumption = 0.5
    await ldata.energy.correct_energy_values(ldata.data, accumulate=False)
    breaker = ldata.data.breakers[PANEL_BREAKER.id]
    assert breaker.energy_consumption == PANEL_BREAKER.energy_consumption


# --- Remote trip ---


@pytest.mark.parametrize(
    ("remote_trip", "expected"),
    [(True, STATE_SOFTWARE_TRIP), (False, STATE_MANUAL_ON)],
)
async def test_poll_keeps_remote_trip(
    ldata, mock_client, remote_trip, expected
) -> None:
    """Test a poll keeps a Gen 1 trip while the server's trip flag is on."""
    ldata.data.breakers[PANEL_BREAKER.id].current_state = STATE_SOFTWARE_TRIP
    mock_client.get_panel_breakers.return_value = [
        replace(PANEL_BREAKER, remote_trip=remote_trip)
    ]
    await ldata._async_update_data()
    assert ldata.data.breakers[PANEL_BREAKER.id].current_state == expected


# --- Stalled push stream ---


@pytest.mark.parametrize(
    ("message", "stalled"),
    [
        (STATUS_MESSAGE, True),
        (_breaker_message(bleRSSI=-40), True),
        (_breaker_message(power=0), False),
        (_breaker_message(energyConsumption=0.5), False),
    ],
)
async def test_only_readings_count_as_measurements(ldata, message, stalled) -> None:
    """Test status messages don't hide a stalled push stream."""
    _age_measurements(ldata)
    ldata.ws_manager._handle_ws_notification(deepcopy(message))
    assert ldata.ws_manager.measurements_stalled(MOCK_PANEL.id) is stalled


@pytest.mark.parametrize(
    "message",
    [
        {
            "modelName": "IotWhem",
            "modelId": MOCK_WHEM.id,
            "data": {"IotCt": [{"id": MOCK_CT.id, "activePower": 5}]},
        },
        {
            "modelName": "IotCt",
            "modelId": MOCK_CT.id,
            "data": {"activePower": 5},
        },
        {
            "modelName": "ResidentialBreaker",
            "modelId": MOCK_BREAKER_GEN1.id,
            "data": {"power": 5},
        },
    ],
)
async def test_lwhem_readings_count_as_measurements(lwhem, message) -> None:
    """Test every kind of LWHEM reading is credited to its hub."""
    _age_measurements(lwhem)
    lwhem.ws_manager._handle_ws_notification(deepcopy(message))
    assert not lwhem.ws_manager.measurements_stalled(MOCK_WHEM.id)


async def test_quiet_panel_does_not_reconnect(ldata) -> None:
    """Test unchanged readings never cause a reconnect."""
    _age_measurements(ldata)
    await ldata._async_update_data()
    ldata.ws_manager._force_reconnect.assert_not_called()


async def test_healthy_panel_does_not_reconnect(ldata, mock_client) -> None:
    """Test a changed reading is fine while readings are being pushed."""
    ldata.ws_manager._last_measurement = {MOCK_PANEL.id: time.monotonic()}
    mock_client.get_panel_breakers.return_value = [replace(PANEL_BREAKER, power=0)]
    await ldata._async_update_data()
    ldata.ws_manager._force_reconnect.assert_not_called()


async def test_stalled_panel_reconnects_with_cooldown(ldata, mock_client) -> None:
    """Test a stalled panel reconnects, but not on every poll."""
    _age_measurements(ldata)
    reconnect = ldata.ws_manager._force_reconnect
    for power in (0, 500, 0):
        mock_client.get_panel_breakers.return_value = [
            replace(PANEL_BREAKER, power=power)
        ]
        await ldata._async_update_data()
    reconnect.assert_called_once()

    ldata.ws_manager._last_stall_reconnect -= STALL_RECONNECT_COOLDOWN
    mock_client.get_panel_breakers.return_value = [replace(PANEL_BREAKER, power=500)]
    await ldata._async_update_data()
    assert reconnect.call_count == 2


async def test_connect_restarts_measurement_clock(ldata) -> None:
    """Test a new connection gets a full timeout before it looks stalled."""
    _age_measurements(ldata)
    await ldata.ws_manager.connect()
    assert not ldata.ws_manager.measurements_stalled(MOCK_PANEL.id)
    ldata.ws_manager._stop_keepalive()


async def test_healthy_lwhem_not_polled(lwhem, mock_client) -> None:
    """Test a LWHEM that is pushing readings is not polled."""
    lwhem.ws_manager._last_measurement = {MOCK_WHEM.id: time.monotonic()}
    await lwhem._async_update_data()
    mock_client.get_whem.assert_not_called()


async def test_stalled_lwhem_refreshed_while_connected(lwhem, mock_client) -> None:
    """Test a stalled LWHEM is refreshed, and reconnected if readings changed."""
    _age_measurements(lwhem)
    mock_client.get_cts.return_value = [replace(MOCK_CT, active_power=900)]
    await lwhem._async_update_data()
    assert lwhem.data.cts[str(MOCK_CT.id)].active_power == 900
    # The keepalive manages bandwidth while the WS is up
    mock_client.set_whem_bandwidth.assert_not_called()
    lwhem.ws_manager._force_reconnect.assert_called_once()
