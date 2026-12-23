"""Breaker panel layout data for the Leviton integration.

Builds a per-hub description of the physical panel (size, breaker positions,
labels, and what each breaker's face should show) from coordinator data and
streams it to the frontend card.
"""

from __future__ import annotations

from collections.abc import Callable
import re
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryState,
)
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import (
    BREAKER_OFF_STATES,
    BREAKER_OFFLINE_STATES,
    CONF_READ_ONLY,
    DEFAULT_READ_ONLY,
    DOMAIN,
    STATE_AFCI_MISWIRE,
    STATE_AFCI_PARALLEL_FAULT,
    STATE_AFCI_SERIAL_ARC_5A,
    STATE_AFCI_SERIAL_ARC_10A,
    STATE_AFCI_SERIAL_ARC_15A,
    STATE_AFCI_SERIAL_ARC_20A,
    STATE_AFCI_SERIAL_ARC_30A,
    STATE_COMMUNICATING,
    STATE_GFCI_FAULT,
    STATE_MANUAL_OFF,
    STATE_MANUAL_ON,
    STATE_OVERCURRENT_TRIP_1,
    STATE_OVERCURRENT_TRIP_2,
    STATE_OVERLOAD_TRIP,
    STATE_REMOTE_OFF,
    STATE_REMOTE_ON,
    STATE_SHORT_CIRCUIT_TRIP,
    STATE_SOFTWARE_TRIP,
)
from .coordinator import LevitonData
from .entity import find_device

_AFCI_FAULT_STATES = frozenset(
    {
        STATE_AFCI_MISWIRE,
        STATE_AFCI_PARALLEL_FAULT,
        STATE_AFCI_SERIAL_ARC_5A,
        STATE_AFCI_SERIAL_ARC_10A,
        STATE_AFCI_SERIAL_ARC_15A,
        STATE_AFCI_SERIAL_ARC_20A,
        STATE_AFCI_SERIAL_ARC_30A,
    }
)

# Everything in BREAKER_OFF_STATES except a manual switch-off is a trip/fault.
_TRIP_STATES = BREAKER_OFF_STATES - {STATE_MANUAL_OFF}

# Why a breaker tripped, as a key the card turns into words.
_TRIP_CAUSES = {
    STATE_SOFTWARE_TRIP: "remote",
    STATE_GFCI_FAULT: "gfci",
    STATE_AFCI_MISWIRE: "miswire",
    STATE_AFCI_PARALLEL_FAULT: "arc_parallel",
    STATE_AFCI_SERIAL_ARC_5A: "arc_series",
    STATE_AFCI_SERIAL_ARC_10A: "arc_series",
    STATE_AFCI_SERIAL_ARC_15A: "arc_series",
    STATE_AFCI_SERIAL_ARC_20A: "arc_series",
    STATE_AFCI_SERIAL_ARC_30A: "arc_series",
    STATE_OVERCURRENT_TRIP_1: "overcurrent",
    STATE_OVERCURRENT_TRIP_2: "overcurrent",
    STATE_OVERLOAD_TRIP: "overload",
    STATE_SHORT_CIRCUIT_TRIP: "short_circuit",
}

# remoteState values that mean a Gen 2 breaker is not being held off. It is
# empty or UNKNOWN on breakers that never received a remote command.
_REMOTE_ON_STATES = frozenset({None, "", "UNKNOWN", STATE_REMOTE_ON})

# Catalog numbers look like LB120-GST: LB, pole count digit, amps, "-", then
# the protection code, S for smart, and T on Gen 2. Protection codes: 0 none
# (standard), G GFCI (5 mA), E GFPE (30 mA), A AFCI, D dual function. Real
# examples: LB220-0ST, LB120-GST, LB115-AST; Gen 1 drops the T (LB115-DS).
_MODEL_RE = re.compile(r"^LB\d{3}-([0A-Z]??)S?T?$")
_PROTECTION_CODES = {
    "": "none",
    "0": "none",
    "G": "gfci",
    "E": "gfci",
    "A": "afci",
    "D": "dual",
}


# Available breaker sizes (amps) by (poles, protection). "none" is a regular
# breaker. There is no dual-function 2-pole breaker. The larger 2-pole regular
# sizes below are only made as basic (non-smart) breakers.
_RATINGS: dict[tuple[int, str], frozenset[int]] = {
    (1, "none"): frozenset({15, 20, 25, 30}),
    (1, "afci"): frozenset({15, 20}),
    (1, "gfci"): frozenset({15, 20, 25, 30}),
    (1, "dual"): frozenset({15, 20}),
    (2, "none"): frozenset({15, 20, 25, 30, 35, 40, 45, 50, 60}),
    (2, "afci"): frozenset({15, 20}),
    (2, "gfci"): frozenset({15, 20, 25, 30, 40, 50, 60}),
}
_BASIC_ONLY_2POLE_RATINGS = frozenset({70, 80, 90, 100, 110, 125})


def _rating_fits(breaker: Any, protection: str) -> bool:
    """Return True if the breaker's size exists for this pole count and type."""
    rating = breaker.current_rating
    if rating is None:
        return True
    allowed = _RATINGS.get((breaker.poles, protection), frozenset())
    if breaker.poles == 2 and protection == "none" and not breaker.is_smart:
        allowed = allowed | _BASIC_ONLY_2POLE_RATINGS
    return rating in allowed


def _protection(breaker: Any) -> str:
    """Return none / gfci / afci / dual for a breaker.

    Primary source is the catalog number. If the model is unrecognized, fall
    back to which protection firmware the breaker reports, checked against the
    sizes that exist for that type.
    """
    match = _MODEL_RE.match((breaker.model or "").upper())
    if match and match.group(1) in _PROTECTION_CODES:
        return _PROTECTION_CODES[match.group(1)]
    gfci = bool(breaker.firmware_version_gfci)
    afci = bool(breaker.firmware_version_afci)
    guess = "dual" if gfci and afci else "gfci" if gfci else "afci" if afci else "none"
    # Model unrecognized: only trust the firmware guess if that type is actually
    # sold in this size and pole count.
    return guess if _rating_fits(breaker, guess) else "none"


def _indicators(breaker: Any, protection: str) -> list[str]:
    """Indicator lights this breaker has, in face order (top to bottom)."""
    if not breaker.is_smart:
        return []
    lights: list[str] = []
    if protection in ("afci", "dual"):
        lights.append("af")
    if protection in ("gfci", "dual"):
        lights.append("gf")
    if breaker.is_gen2:
        lights.append("off")  # Gen 1 is remotely tripped, not turned off
    return lights


def _trip_state(breaker: Any) -> str | None:
    """Return the trip/fault state, from either pole, or None if not tripped."""
    states = [breaker.current_state]
    if breaker.poles == 2:
        states.append(breaker.current_state_2)
    return next((state for state in states if state in _TRIP_STATES), None)


def _lit(breaker: Any, indicators: list[str]) -> list[str]:
    """Indicator lights that are currently lit."""
    lit: list[str] = []
    state = _trip_state(breaker)
    if "gf" in indicators and state == STATE_GFCI_FAULT:
        lit.append("gf")
    if "af" in indicators and state in _AFCI_FAULT_STATES:
        lit.append("af")
    if "off" in indicators and breaker.remote_state == STATE_REMOTE_OFF:
        lit.append("off")
    return lit


def _window(breaker: Any) -> str:
    """Status window: on (green), tripped (red), off (white) or none (grey, basic)."""
    if not breaker.is_smart:
        return "none"
    if _trip_state(breaker):
        return "tripped"
    state = breaker.current_state
    if state == STATE_MANUAL_OFF or state in BREAKER_OFFLINE_STATES:
        return "off"
    return "on"


def _status(breaker: Any, hub_online: bool) -> str | None:
    """What the card's breaker dialog is about; None for basic breakers.

    Only `on` and `remote_off` are states the card offers to act on, so
    anything unexpected is `unknown` rather than guessed to be on.
    """
    if not breaker.is_smart:
        return None
    state = breaker.current_state
    if _trip_state(breaker):
        return "tripped"
    if not hub_online or state in BREAKER_OFFLINE_STATES:
        return "offline"
    if state == STATE_MANUAL_OFF:
        return "off"
    if breaker.is_gen2:
        if breaker.remote_state == STATE_REMOTE_OFF:
            return "remote_off"
        if breaker.remote_state not in _REMOTE_ON_STATES:
            return "unknown"
    return "on" if state in (STATE_MANUAL_ON, STATE_COMMUNICATING) else "unknown"


def _panel_size(declared: int | None, breakers: list[Any]) -> int:
    """Return the number of breaker spaces, always even.

    Uses the size the hub reports, but never less than what the discovered
    breakers need (a 2-pole breaker at position p also occupies p + 2).
    """
    needed = max((b.position + 2 * (b.poles - 1) for b in breakers), default=0)
    size = max(declared or 0, needed)
    return size + (size % 2)


def _breaker_entry(breaker: Any, hub_online: bool = True) -> dict[str, Any]:
    """Serialize one breaker for the frontend."""
    protection = _protection(breaker)
    indicators = _indicators(breaker, protection)
    return {
        "id": breaker.id,
        "position": breaker.position,
        "poles": breaker.poles,
        "name": breaker.name or "",
        "rating": breaker.current_rating,
        "smart": breaker.is_smart,
        "gen": 2 if breaker.is_gen2 else 1 if breaker.is_smart else None,
        "protection": protection,
        "indicators": indicators,
        "lit": _lit(breaker, indicators),
        "window": _window(breaker),
        "status": _status(breaker, hub_online),
        "trip_cause": _TRIP_CAUSES.get(_trip_state(breaker) or ""),
    }


def build_layouts(data: LevitonData) -> list[dict[str, Any]]:
    """Return one layout per hub (LWHEM or LDATA panel)."""
    layouts: list[dict[str, Any]] = []

    for whem_id, whem in data.whems.items():
        breakers = [
            b
            for b in data.breakers.values()
            if b.iot_whem_id == whem_id and not b.is_lsbma
        ]
        layouts.append(
            {
                "hub_id": whem_id,
                "hub_type": "whem",
                "name": whem.name or f"LWHEM {whem_id}",
                "size": _panel_size(whem.panel_size, breakers),
                "breakers": [_breaker_entry(b, whem.connected) for b in breakers],
            }
        )

    for panel_id, panel in data.panels.items():
        breakers = [
            b
            for b in data.breakers.values()
            if b.residential_breaker_panel_id == panel_id and not b.is_lsbma
        ]
        layouts.append(
            {
                "hub_id": panel_id,
                "hub_type": "ldata",
                "name": panel.name or f"Panel {panel_id}",
                "size": _panel_size(panel.panel_size, breakers),
                "breakers": [_breaker_entry(b, panel.is_online) for b in breakers],
            }
        )

    return layouts


def build_all_layouts(datas: list[LevitonData]) -> list[dict[str, Any]]:
    """Return the layouts of every hub across all accounts, in a stable order.

    The card shows one panel at a time and lets the user switch between them,
    so the order must not shuffle between updates. Panels are sorted by name
    (then hub id). A hub reachable from two accounts is only listed once.
    """
    seen: set[str] = set()
    layouts: list[dict[str, Any]] = []
    for data in datas:
        for layout in build_layouts(data):
            if layout["hub_id"] in seen:
                continue
            seen.add(layout["hub_id"])
            layouts.append(layout)
    layouts.sort(key=lambda layout: (layout["name"].casefold(), layout["hub_id"]))
    return layouts


def add_areas(hass: HomeAssistant, layouts: list[dict[str, Any]]) -> None:
    """Set each layout's `area_id` to the area its hub device is assigned to.

    Users place panels in rooms the usual way (device page > Area); the card's
    `area` option uses this to offer only the panels in that room.
    """
    registry = dr.async_get(hass)
    entry_ids = [entry.entry_id for entry in hass.config_entries.async_entries(DOMAIN)]
    for layout in layouts:
        # The same hub can belong to more than one account; use the first found.
        device = next(
            (
                found
                for entry_id in entry_ids
                if (found := find_device(registry, layout["hub_id"], entry_id))
            ),
            None,
        )
        layout["area_id"] = device.area_id if device else None


def add_controls(hass: HomeAssistant, layouts: list[dict[str, Any]]) -> None:
    """Set each breaker's `control` to the entity that operates it, or None.

    The card acts through the regular switch (Gen 2) and trip button (Gen 1)
    entities, so user permissions, the logbook and read-only mode all apply.
    """
    registry = er.async_get(hass)
    # Read-only mode leaves old control entities in the registry; skip them.
    prefixes = [
        entry.unique_id or ""
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
        and not entry.options.get(CONF_READ_ONLY, DEFAULT_READ_ONLY)
    ]

    def _entity_id(breaker: dict[str, Any]) -> str | None:
        if not breaker["smart"]:
            return None
        platform, key = (
            ("switch", "breaker") if breaker["gen"] == 2 else ("button", "trip")
        )
        for prefix in prefixes:
            entity_id = registry.async_get_entity_id(
                platform, DOMAIN, f"{prefix}_{breaker['id']}_{key}"
            )
            entity = registry.async_get(entity_id) if entity_id else None
            if entity is not None and entity.disabled_by is None:
                return entity.entity_id
        return None

    for layout in layouts:
        for breaker in layout["breakers"]:
            breaker["control"] = _entity_id(breaker)


def _loaded_runtimes(hass: HomeAssistant) -> list[Any]:
    """Return runtime data for every loaded Leviton config entry."""
    runtimes = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        runtime = getattr(entry, "runtime_data", None)
        if entry.state is ConfigEntryState.LOADED and runtime is not None:
            runtimes.append(runtime)
    return runtimes


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/subscribe_panel_layout"}
)
@callback
def ws_subscribe_panel_layout(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Send panel layouts now and again whenever what the card shows changes.

    Covers every hub of every loaded Leviton account. If an account is added,
    reloaded or removed while the card is open, the listeners are rewired so
    the card's panel list stays current.
    """
    last: list[dict[str, Any]] | None = None
    coordinator_unsubs: list[Callable[[], None]] = []

    @callback
    def _push() -> None:
        nonlocal last
        layouts = build_all_layouts(
            [
                runtime.coordinator.data
                for runtime in _loaded_runtimes(hass)
                if runtime.coordinator.data is not None
            ]
        )
        add_areas(hass, layouts)
        add_controls(hass, layouts)
        # Coordinator updates arrive every few seconds with power data the
        # card doesn't show; only forward real changes.
        if layouts == last:
            return
        last = layouts
        connection.send_message(websocket_api.event_message(msg["id"], layouts))

    @callback
    def _listen_to_coordinators() -> None:
        while coordinator_unsubs:
            coordinator_unsubs.pop()()
        coordinator_unsubs.extend(
            runtime.coordinator.async_add_listener(_push)
            for runtime in _loaded_runtimes(hass)
        )

    @callback
    def _entry_changed(_change: Any, entry: ConfigEntry) -> None:
        if entry.domain != DOMAIN:
            return
        _listen_to_coordinators()
        _push()

    @callback
    def _device_updated(_event: Event[dr.EventDeviceRegistryUpdatedData]) -> None:
        # A panel may have been moved to another area. _push drops no-op updates.
        _push()

    _listen_to_coordinators()
    unsub_entries = async_dispatcher_connect(
        hass, SIGNAL_CONFIG_ENTRY_CHANGED, _entry_changed
    )
    unsub_devices = hass.bus.async_listen(
        dr.EVENT_DEVICE_REGISTRY_UPDATED, _device_updated
    )

    @callback
    def _unsubscribe() -> None:
        unsub_entries()
        unsub_devices()
        while coordinator_unsubs:
            coordinator_unsubs.pop()()

    connection.subscriptions[msg["id"]] = _unsubscribe
    connection.send_result(msg["id"])
    _push()
