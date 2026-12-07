"""Local management and monitoring for NETGEAR switches."""

from __future__ import annotations

from asyncio import TimerHandle
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from homeassistant.const import CONF_HOST, Platform
from homeassistant.core import HomeAssistant

from .const import DOMAIN, GS_MODEL, MODEL, POLL_SECONDS
from .coordinator import Connection, SwitchCoordinator, SwitchEntry, make_connection
from .data import Snapshot

PLATFORMS = (Platform.SENSOR, Platform.BINARY_SENSOR, Platform.SWITCH)


@dataclass
class _Probe:
    connection: Connection
    snapshot: Snapshot
    expiry: TimerHandle


def connection_key(settings: Mapping[str, Any]) -> tuple[str, str, int | None]:
    model = settings.get("model", MODEL)
    return model, settings[CONF_HOST], settings.get("port", 161) if model == GS_MODEL else None


def keep_probe(hass: HomeAssistant, connection: Connection, snapshot: Snapshot) -> None:
    """Hand the logged-in flow session to entry setup without a second login."""
    origin = connection_key(connection.settings)
    pending = hass.data.setdefault(DOMAIN, {})
    if previous := pending.pop(origin, None):
        previous.expiry.cancel()
        previous.connection.detach()

    def expire() -> None:
        pending.pop(origin, None)
        connection.detach()

    pending[origin] = _Probe(connection, snapshot, hass.loop.call_later(POLL_SECONDS, expire))


async def async_setup_entry(hass: HomeAssistant, entry: SwitchEntry) -> bool:
    probe: _Probe | None = hass.data.get(DOMAIN, {}).pop(connection_key(entry.data), None)
    if probe:
        probe.expiry.cancel()
        if probe.connection.settings != dict(entry.data):
            probe.connection.detach()
            probe = None
    connection = probe.connection if probe else make_connection(hass, entry.data)
    entry.async_on_unload(connection.detach)
    coordinator = SwitchCoordinator(hass, entry, connection)
    if probe:
        coordinator.async_set_updated_data(probe.snapshot)
    else:
        await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SwitchEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
