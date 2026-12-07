"""Controls for the switch's physical status indicators."""

from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .client import LED_COMMANDS
from .const import MODEL
from .coordinator import SwitchEntry
from .entity import NetgearEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: SwitchEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Register one configuration switch per supported LED command."""
    if entry.data.get("model", MODEL) != MODEL:
        return
    async_add_entities(
        NetgearLedSwitch(entry, SwitchEntityDescription(key=key, entity_category=EntityCategory.CONFIG))
        for key in LED_COMMANDS
    )


class NetgearLedSwitch(NetgearEntity, SwitchEntity):
    """Control an indicator and display its last confirmed device state."""

    def __init__(self, entry: SwitchEntry, description: SwitchEntityDescription) -> None:
        super().__init__(entry, description)
        self._attr_unique_id = f"{self._attr_unique_id}:control"

    @property
    def is_on(self) -> bool | None:
        value = self.coordinator.data.values.get(self._key)
        return value if isinstance(value, bool) else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_led(self._key, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_led(self._key, False)
