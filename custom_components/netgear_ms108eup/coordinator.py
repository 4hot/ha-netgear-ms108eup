"""Coordinate the device's single session and its per-port counter baselines."""

from __future__ import annotations

from asyncio import Lock
from collections.abc import Mapping
from dataclasses import replace
from datetime import timedelta
from functools import partial
import logging
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryError, HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import LED_COMMANDS, AuthenticationError, NetgearClient, NetgearError, UnsupportedModel
from .const import DOMAIN, GS_MODEL, MODEL, POLL_SECONDS
from .data import LED_FIELDS, DataError, Document, FirmwareError, Snapshot, Telemetry, metadata
from .gs108tv3 import Gs108tConnection

_LOGGER = logging.getLogger(__name__)


def hardware_id(snapshot: Snapshot) -> str | None:
    """Prefer the serial number, with a MAC fallback for pages that lack it."""
    if snapshot.serial:
        return f"serial-{snapshot.serial}"
    if snapshot.mac:
        return f"mac-{snapshot.mac}"
    return None


def _matches_hardware(unique_id: str | None, mac: str | None, serial: str | None) -> bool:
    if unique_id is None:
        return True
    return (serial is not None and unique_id == f"serial-{serial}") or (
        mac is not None and unique_id == f"mac-{mac}"
    )


def matches_device(unique_id: str | None, snapshot: Snapshot) -> bool:
    return _matches_hardware(unique_id, snapshot.mac, snapshot.serial)


def _read_led(body: bytes, *, key: str, expected_id: str | None) -> bool:
    page = Document(body)
    _, mac, serial, _ = metadata(page)
    if not _matches_hardware(expected_id, mac, serial):
        raise DataError("The address returned a different switch identity")
    state = page.checkboxes.get(LED_FIELDS[key])
    if not isinstance(state, bool):
        raise DataError("Switch did not report an unambiguous LED state")
    return state


class SwitchConnection:
    """Keep cookies and traffic history scoped to one switch."""

    def __init__(self, hass: HomeAssistant, settings: Mapping[str, Any]) -> None:
        self.hass = hass
        self.settings = dict(settings)
        verify_ssl = settings[CONF_VERIFY_SSL]
        self.session = async_create_clientsession(
            hass, verify_ssl=verify_ssl, auto_cleanup=False, cookie_jar=aiohttp.DummyCookieJar()
        )
        self.client = NetgearClient(
            self.session, settings[CONF_HOST], settings[CONF_PASSWORD], verify_ssl=verify_ssl
        )
        self.telemetry = Telemetry(interval=POLL_SECONDS)

    async def async_read(self) -> Snapshot:
        pages = await self.client.async_read()
        parse = partial(
            self.telemetry.parse, pages, generation=self.client.generation,
            unsupported=frozenset(self.client.unsupported),
        )
        return await self.hass.async_add_executor_job(parse)

    def detach(self) -> None:
        """Release this session while preserving HA's shared TCP connector."""
        self.session.detach()


type SwitchEntry = ConfigEntry[SwitchCoordinator]
type Connection = SwitchConnection | Gs108tConnection


def make_connection(hass: HomeAssistant, settings: Mapping[str, Any]) -> Connection:
    model = settings.get("model", MODEL)
    if model == GS_MODEL:
        return Gs108tConnection(hass, settings)
    if model == MODEL:
        return SwitchConnection(hass, settings)
    raise UnsupportedModel("Unsupported NETGEAR switch model")


class SwitchCoordinator(DataUpdateCoordinator[Snapshot]):
    def __init__(self, hass: HomeAssistant, entry: SwitchEntry, connection: Connection) -> None:
        super().__init__(
            hass, _LOGGER, name=DOMAIN, config_entry=entry,
            update_interval=timedelta(seconds=POLL_SECONDS), always_update=False,
        )
        self.connection = connection
        self._io_lock = Lock()

    async def async_set_led(self, key: str, enabled: bool) -> None:
        """Publish the state only after the switch confirms it on its dashboard."""
        if not isinstance(self.connection, SwitchConnection) or key not in LED_COMMANDS or not isinstance(enabled, bool):
            raise HomeAssistantError("Unsupported LED command")
        try:
            async with self._io_lock:
                expected_id = self.config_entry.unique_id or hardware_id(self.data)
                read_state = partial(_read_led, key=key, expected_id=expected_id)
                await self.connection.client.async_set_led(key, enabled, read_state)
                self.async_set_updated_data(
                    replace(self.data, values={**self.data.values, key: enabled})
                )
        except (NetgearError, DataError) as err:
            # A POST with a lost response may have reached the device. Read once
            # through the ordinary coordinator path without resending the command.
            await self.async_request_refresh()
            raise HomeAssistantError(str(err)) from err

    async def _async_update_data(self) -> Snapshot:
        try:
            async with self._io_lock:
                snapshot = await self.connection.async_read()
        except AuthenticationError as err:
            raise ConfigEntryAuthFailed("The switch rejected the password") from err
        except (UnsupportedModel, FirmwareError) as err:
            raise ConfigEntryError("Unsupported switch or firmware") from err
        except (NetgearError, DataError) as err:
            raise UpdateFailed(str(err)) from err
        if not matches_device(self.config_entry.unique_id, snapshot):
            raise UpdateFailed("The address returned a different switch identity")
        return snapshot
