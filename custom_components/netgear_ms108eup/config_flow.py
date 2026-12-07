"""Connect to a switch using the management protocol for its model."""

from __future__ import annotations

from ipaddress import ip_address
import re
from typing import Any
from urllib.parse import urlsplit

import voluptuous as vol
from yarl import URL
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_VERIFY_SSL
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from . import connection_key, keep_probe
from .client import AuthenticationError, NetgearError, SessionConflict, UnsupportedModel
from .const import DOMAIN, GS_MODEL, MODEL
from .coordinator import hardware_id, make_connection, matches_device
from .data import DataError, FirmwareError

PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
COMMUNITY = "community"
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def normalize_origin(value: str) -> str:
    """Accept an origin, or a bare switch host with optional port."""
    value = value.strip()
    if "://" not in value:
        value = "https://" + value
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"} or not parsed.hostname
        or parsed.username is not None or parsed.password is not None
        or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
        or any(c.isspace() or ord(c) < 32 for c in value) or "\\" in value
    ):
        raise ValueError("Invalid switch address")
    if parsed.port == 0:
        raise ValueError("Invalid port")
    return str(URL(value).origin())


def normalize_snmp_host(value: str) -> str:
    """Canonical IP address or DNS hostname, with a separate UDP port field."""
    host = value.strip()
    if host.startswith("[") and host.endswith("]") and ":" in host:
        host = host[1:-1]
    if not host or any(c in host for c in "/\\@?#") or any(c.isspace() for c in host):
        raise ValueError("Invalid SNMP host")
    try:
        return str(ip_address(host))
    except ValueError:
        pass
    name = host.removesuffix(".").encode("idna").decode("ascii").lower()
    if (len(name) > 253 or not all(DNS_LABEL.fullmatch(label) for label in name.split("."))
            or all(c in "0123456789." for c in name)):
        raise ValueError("Invalid SNMP host")
    return name


class NetgearConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        if user_input is None:
            return self.async_show_form(
                step_id="user",
                data_schema=vol.Schema({vol.Required("model", default=MODEL): vol.In((MODEL, GS_MODEL))}),
            )
        # Older callers may start setup with a complete HTTP configuration.
        if CONF_HOST in user_input:
            model = user_input.get("model", MODEL)
            return await self._connection_form(
                "gs108tv3" if model == GS_MODEL else "ms108eup", user_input, model
            )
        if user_input["model"] == GS_MODEL:
            return await self.async_step_gs108tv3()
        return await self.async_step_ms108eup()

    async def async_step_ms108eup(self, user_input=None):
        return await self._connection_form("ms108eup", user_input, MODEL)

    async def async_step_gs108tv3(self, user_input=None):
        return await self._connection_form("gs108tv3", user_input, GS_MODEL)

    async def async_step_reconfigure(self, user_input=None):
        entry = self._get_reconfigure_entry()
        if entry.data.get("model") == GS_MODEL:
            return await self.async_step_gs_reconfigure(user_input)
        return await self._connection_form("reconfigure", user_input, MODEL, entry)

    async def async_step_gs_reconfigure(self, user_input=None):
        return await self._connection_form("gs_reconfigure", user_input, GS_MODEL, self._get_reconfigure_entry())

    async def async_step_reauth(self, entry_data):
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        entry = self._get_reauth_entry()
        if entry.data.get("model") == GS_MODEL:
            return await self.async_step_gs_reauth_confirm(user_input)
        return await self._connection_form("reauth_confirm", user_input, MODEL, entry)

    async def async_step_gs_reauth_confirm(self, user_input=None):
        return await self._connection_form("gs_reauth_confirm", user_input, GS_MODEL, self._get_reauth_entry())

    async def _connection_form(self, step: str, user_input: dict[str, Any] | None, model: str, entry=None):
        is_snmp = model == GS_MODEL
        is_reconfigure = self.source == config_entries.SOURCE_RECONFIGURE
        is_reauth = self.source == config_entries.SOURCE_REAUTH
        credential = COMMUNITY if is_snmp else CONF_PASSWORD
        settings = dict(entry.data) if entry else {"model": model}
        if is_snmp:
            settings.setdefault(CONF_PORT, 161)
        else:
            settings.setdefault(CONF_VERIFY_SSL, True)
        errors: dict[str, str] = {}
        if user_input is not None:
            settings.update(user_input)
            if is_reconfigure and not user_input.get(credential):
                settings[credential] = entry.data[credential]
            try:
                normalize = normalize_snmp_host if is_snmp else normalize_origin
                settings[CONF_HOST] = normalize(settings[CONF_HOST])
            except (ValueError, UnicodeError):
                errors[CONF_HOST] = "invalid_snmp_host" if is_snmp else "invalid_host"
            if not settings.get(credential):
                errors[credential] = "missing_community" if is_snmp else "invalid_auth"
            if not errors:
                for other in self._async_current_entries():
                    if other != entry and connection_key(other.data) == connection_key(settings):
                        return self.async_abort(reason="already_configured")
                if is_reconfigure and settings == dict(entry.data):
                    return self.async_abort(reason="reconfigure_successful")
                if entry is None:
                    await self.async_set_unique_id(f"setup-{connection_key(settings)}")
                try:
                    return await self._validate_switch(settings, entry)
                except AuthenticationError:
                    errors["base"] = "snmp_connection" if is_snmp else "invalid_auth"
                except SessionConflict:
                    errors["base"] = "session_conflict"
                except (UnsupportedModel, FirmwareError):
                    errors["base"] = "wrong_snmp_model" if is_snmp else "unsupported_device"
                except DataError:
                    errors["base"] = "snmp_data" if is_snmp else "unsupported_data"
                except NetgearError:
                    errors["base"] = "snmp_connection" if is_snmp else "cannot_connect"

        schema = {}
        if not is_reauth:
            host = settings.get(CONF_HOST, "")
            schema[vol.Required(CONF_HOST, default=host)] = str
            if is_snmp:
                schema[vol.Required(CONF_PORT, default=settings[CONF_PORT])] = vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=65535)
                )
            else:
                schema[vol.Required(CONF_VERIFY_SSL, default=settings[CONF_VERIFY_SSL])] = bool
        credential_key = vol.Optional(credential) if is_reconfigure else vol.Required(credential)
        schema[credential_key] = PASSWORD
        return self.async_show_form(step_id=step, data_schema=vol.Schema(schema), errors=errors)

    async def _validate_switch(self, settings, entry):
        connection = make_connection(self.hass, settings)
        retained = False
        try:
            snapshot = await connection.async_read()
            if entry is not None:
                if not matches_device(entry.unique_id, snapshot):
                    return self.async_abort(reason="wrong_device")
            else:
                await self.async_set_unique_id(hardware_id(snapshot))
                self._abort_if_unique_id_configured()
            keep_probe(self.hass, connection, snapshot)
            retained = True
            if entry is not None:
                return self.async_update_reload_and_abort(entry, data=settings)
            model = settings.get("model", MODEL)
            host = settings[CONF_HOST] if model == GS_MODEL else URL(settings[CONF_HOST]).host
            return self.async_create_entry(title=f"NETGEAR {model} ({host})", data=settings)
        finally:
            if not retained:
                connection.detach()
