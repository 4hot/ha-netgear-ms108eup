"""Diagnostics with protocol status and no connection or device identifiers."""

from homeassistant.core import HomeAssistant

from .coordinator import SwitchEntry


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: SwitchEntry) -> dict:
    coordinator = entry.runtime_data
    snapshot = coordinator.data
    return {
        "firmware": snapshot.firmware,
        "last_update_success": coordinator.last_update_success,
        "pages": {key: value for key, value in snapshot.values.items() if key.startswith("read.")},
        "populated_fields": sum(value is not None for value in snapshot.values.values()),
    }
