"""The Leviton Load Center integration."""

from __future__ import annotations

import hashlib
from pathlib import Path

from aioleviton import (
    LevitonAuthError,
    LevitonClient,
    LevitonConnectionError,
    LevitonTwoFactorRequired,
)

from homeassistant.components import websocket_api
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.typing import ConfigType

from .const import CONF_TOKEN, CONF_USER_ID, DOMAIN, LOGGER
from .coordinator import (
    LevitonConfigEntry,
    LevitonCoordinator,
    LevitonData,
    LevitonRuntimeData,
)
from .entity import (
    find_device,
    panel_device_info,
    should_include_breaker,
    whem_device_info,
)
from .panel_layout import ws_subscribe_panel_layout

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

CARD_URL = f"/{DOMAIN}/leviton-panel-card.js"
CARD_PATH = Path(__file__).parent / "www" / "leviton-panel-card.js"


def _card_version() -> str:
    """Short hash of the card file, so browsers fetch it again after an update."""
    return hashlib.sha256(CARD_PATH.read_bytes()).hexdigest()[:10]


PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.SENSOR,
    Platform.SWITCH,
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the websocket command and the panel card resource."""
    websocket_api.async_register_command(hass, ws_subscribe_panel_layout)
    if "frontend" not in hass.config.components:
        # No UI (e.g. a headless or test instance): nothing to serve the card to.
        return True
    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(
                CARD_URL,
                str(CARD_PATH),
                False,
            )
        ]
    )
    # Browsers and the companion apps keep the card cached across restarts;
    # a version that changes with the file makes them load the new card.
    version = await hass.async_add_executor_job(_card_version)
    add_extra_js_url(hass, f"{CARD_URL}?v={version}")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: LevitonConfigEntry) -> bool:
    """Set up Leviton from a config entry."""
    session = async_get_clientsession(hass)
    client = LevitonClient(session)

    authenticated = False

    # Try stored token first (avoids 2FA prompt on every restart)
    if CONF_TOKEN in entry.data and CONF_USER_ID in entry.data:
        client.restore_session(entry.data[CONF_TOKEN], entry.data[CONF_USER_ID])
        try:
            await client.get_permissions()
            authenticated = True
        except LevitonAuthError:
            LOGGER.debug("Stored token expired, falling back to login")
            client.restore_session("", "")
        except LevitonConnectionError as err:
            raise ConfigEntryNotReady(err) from err

    # Fall back to email/password login
    if not authenticated:
        try:
            await client.login(
                entry.data[CONF_EMAIL],
                entry.data[CONF_PASSWORD],
            )
        except (LevitonAuthError, LevitonTwoFactorRequired) as err:
            raise ConfigEntryAuthFailed(err) from err
        except LevitonConnectionError as err:
            raise ConfigEntryNotReady(err) from err

        # Update stored token for next restart
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_TOKEN: client.token,
                CONF_USER_ID: client.user_id,
            },
        )

    coordinator = LevitonCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = LevitonRuntimeData(client=client, coordinator=coordinator)

    _cleanup_hidden_devices(hass, entry, coordinator.data)
    entry.runtime_data.hub_device_ids = _register_hubs(hass, entry, coordinator.data)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(entry.add_update_listener(_async_update_options))

    LOGGER.debug("Setup complete for %s", entry.data.get(CONF_EMAIL))
    return True


def _register_hubs(
    hass: HomeAssistant, entry: LevitonConfigEntry, data: LevitonData
) -> dict[str, str]:
    """Register hub devices first, so breakers and CTs can point to them by id."""
    device_reg = dr.async_get(hass)
    hubs = [(whem_id, whem_device_info(whem_id, data)) for whem_id in data.whems]
    hubs += [(panel_id, panel_device_info(panel_id, data)) for panel_id in data.panels]
    hub_device_ids: dict[str, str] = {}
    for hub_id, info in hubs:
        if hasattr(device_reg, "async_get_or_create_from_info"):
            # HA 2026.12+: DeviceInfo is a dataclass; dict-style use is deprecated.
            device = device_reg.async_get_or_create_from_info(
                config_entry_id=entry.entry_id, device_info=info
            )
        else:
            device = device_reg.async_get_or_create(
                config_entry_id=entry.entry_id, **info
            )
        hub_device_ids[hub_id] = device.id
    return hub_device_ids


def _cleanup_hidden_devices(
    hass: HomeAssistant,
    entry: LevitonConfigEntry,
    data: LevitonData,
) -> None:
    """Remove devices for breakers filtered out by options."""
    device_reg = dr.async_get(hass)

    for breaker_id, breaker in data.breakers.items():
        if should_include_breaker(breaker, entry.options):
            continue
        device = find_device(device_reg, breaker_id, entry.entry_id)
        if device is not None:
            LOGGER.debug("Removing hidden breaker device: %s", breaker_id)
            device_reg.async_remove_device(device.id)


async def _async_update_options(hass: HomeAssistant, entry: LevitonConfigEntry) -> None:
    """Reload the integration when options change."""
    LOGGER.debug("Options changed, reloading integration")
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: LevitonConfigEntry) -> bool:
    """Unload a Leviton config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    entry: LevitonConfigEntry,
    device_entry: DeviceEntry,
) -> bool:
    """Allow manual removal of devices no longer in coordinator data."""
    data = entry.runtime_data.coordinator.data
    active_ids: set[str] = set()
    active_ids.update(data.whems)
    active_ids.update(data.panels)
    active_ids.update(data.breakers)
    active_ids.update(data.cts)

    for identifier in device_entry.identifiers:
        if identifier[0] == DOMAIN and identifier[1] in active_ids:
            return False

    return True
