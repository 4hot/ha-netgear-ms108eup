"""Common device and availability handling for NETGEAR switch entities."""

from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MODEL
from .coordinator import SwitchCoordinator, SwitchEntry


class NetgearEntity(CoordinatorEntity[SwitchCoordinator]):
    """An individual value from the shared switch poll."""

    _attr_has_entity_name = True

    def __init__(
        self, entry: SwitchEntry, description: EntityDescription, port: int | None = None
    ) -> None:
        super().__init__(entry.runtime_data)
        self.entity_description = description
        self._key = description.key
        if port is not None:
            self._key = f"port.{port}.{description.key}"
            self._attr_translation_placeholders = {"port": str(port)}
            self._attr_translation_key = f"port_{description.key}"
        else:
            self._attr_translation_key = description.key.replace(".", "_")

        identifier = entry.unique_id or entry.entry_id
        self._attr_unique_id = f"{identifier}:{self._key}"
        snapshot = self.coordinator.data
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, identifier)},
            name=entry.title,
            manufacturer="NETGEAR",
            model=entry.data.get("model", MODEL),
        )
        if snapshot.firmware:
            self._attr_device_info["sw_version"] = snapshot.firmware
        if snapshot.mac:
            self._attr_device_info["connections"] = {(CONNECTION_NETWORK_MAC, snapshot.mac)}
        if snapshot.serial:
            self._attr_device_info["serial_number"] = snapshot.serial

    @property
    def available(self) -> bool:
        """A missing field affects only this entity."""
        return super().available and self.coordinator.data.values.get(self._key) is not None
