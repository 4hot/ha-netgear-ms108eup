"""Port connectivity and model-specific switch settings."""

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import GS_MODEL, MODEL
from .coordinator import SwitchEntry
from .data import PORTS
from .entity import NetgearEntity

PARALLEL_UPDATES = 0

GS_PORT_BINARY_SENSORS = (
    BinarySensorEntityDescription(key="link", device_class=BinarySensorDeviceClass.CONNECTIVITY),
)

PORT_BINARY_SENSORS = (
    *GS_PORT_BINARY_SENSORS,
    BinarySensorEntityDescription(key="poe_admin", icon="mdi:ethernet"),
    BinarySensorEntityDescription(key="flow_control", entity_category=EntityCategory.DIAGNOSTIC),
    BinarySensorEntityDescription(key="poe_long_detection", entity_category=EntityCategory.DIAGNOSTIC),
)

DEVICE_BINARY_SENSORS = tuple(
    BinarySensorEntityDescription(key=f"switch.{key}", entity_category=EntityCategory.DIAGNOSTIC)
    for key in ("uninterrupted_poe", "dhcp", "port_leds", "power_led")
)


async def async_setup_entry(
    hass: HomeAssistant, entry: SwitchEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Register the device settings and each port's flags."""
    device_flags, port_flags = DEVICE_BINARY_SENSORS, PORT_BINARY_SENSORS
    if entry.data.get("model", MODEL) == GS_MODEL:
        device_flags, port_flags = (), GS_PORT_BINARY_SENSORS
    entities = [NetgearBinarySensor(entry, description) for description in device_flags]
    entities.extend(
        NetgearBinarySensor(entry, description, port)
        for port in sorted(PORTS)
        for description in port_flags
    )
    async_add_entities(entities)


class NetgearBinarySensor(NetgearEntity, BinarySensorEntity):
    """A read-only boolean from the latest poll."""

    @property
    def is_on(self) -> bool | None:
        value = self.coordinator.data.values.get(self._key)
        return value if isinstance(value, bool) else None
