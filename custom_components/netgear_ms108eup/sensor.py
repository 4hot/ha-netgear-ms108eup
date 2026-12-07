"""Traffic, PoE and diagnostic sensors supported by each NETGEAR model."""

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    EntityCategory,
    UnitOfDataRate,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfInformation,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import GS_MODEL, MODEL
from .coordinator import SwitchEntry
from .data import PORTS
from .entity import NetgearEntity

PARALLEL_UPDATES = 0


def _rate(key: str) -> SensorEntityDescription:
    return SensorEntityDescription(
        key=key,
        device_class=SensorDeviceClass.DATA_RATE,
        native_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    )


def _power(key: str) -> SensorEntityDescription:
    return SensorEntityDescription(
        key=key,
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
    )


def _byte_counter(key: str) -> SensorEntityDescription:
    return SensorEntityDescription(
        key=key,
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        state_class=SensorStateClass.TOTAL_INCREASING,
    )


GS_PORT_SENSORS = (
    _rate("speed_mbit_s"),
    _byte_counter("rx_bytes"),
    _byte_counter("tx_bytes"),
    _rate("rx_mbit_s"),
    _rate("tx_mbit_s"),
    SensorEntityDescription(
        key="duplex", device_class=SensorDeviceClass.ENUM, options=["full", "half"]
    ),
    SensorEntityDescription(
        key="crc_packets",
        native_unit_of_measurement="packets",
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
)

PORT_SENSORS = (
    *GS_PORT_SENSORS,
    SensorEntityDescription(key="configured_speed", entity_category=EntityCategory.DIAGNOSTIC),
    SensorEntityDescription(key="ingress_limit", entity_category=EntityCategory.DIAGNOSTIC),
    SensorEntityDescription(key="egress_limit", entity_category=EntityCategory.DIAGNOSTIC),
    SensorEntityDescription(
        key="crc_delta", native_unit_of_measurement="packets", state_class=SensorStateClass.MEASUREMENT
    ),
    SensorEntityDescription(
        key="poe_delivery",
        device_class=SensorDeviceClass.ENUM,
        options=["delivering", "searching"],
    ),
    _power("poe_power_w"),
    SensorEntityDescription(
        key="poe_voltage_v",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="poe_current_a",
        device_class=SensorDeviceClass.CURRENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=3,
    ),
    SensorEntityDescription(
        key="poe_temperature_c",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="poe_fault",
        device_class=SensorDeviceClass.ENUM,
        options=[
            "none", "mps_absent", "short", "overload", "power_denied",
            "startup_failure", "over_voltage", "under_voltage", "thermal_shutdown",
        ],
    ),
    SensorEntityDescription(key="poe_class", icon="mdi:ethernet"),
    SensorEntityDescription(key="poe_mode", entity_category=EntityCategory.DIAGNOSTIC),
    SensorEntityDescription(
        key="poe_priority",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.ENUM,
        options=["low", "high", "critical"],
    ),
    SensorEntityDescription(
        key="poe_limit_type",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.ENUM,
        options=["none", "class", "user"],
    ),
    SensorEntityDescription(
        key="poe_limit_w",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
    ),
    SensorEntityDescription(key="poe_detection", entity_category=EntityCategory.DIAGNOSTIC),
)

GS_DEVICE_SENSORS = (
    SensorEntityDescription(key="device.firmware", entity_category=EntityCategory.DIAGNOSTIC),
    SensorEntityDescription(
        key="switch.uptime_s",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="switch.links_up", state_class=SensorStateClass.MEASUREMENT, icon="mdi:ethernet"
    ),
    _rate("switch.rx_mbit_s"),
    _rate("switch.tx_mbit_s"),
)

DEVICE_SENSORS = (
    *GS_DEVICE_SENSORS,
    _power("switch.poe_power_w"),
    *(
        SensorEntityDescription(
            key=f"read.{source}",
            entity_category=EntityCategory.DIAGNOSTIC,
            device_class=SensorDeviceClass.ENUM,
            options=["accepted", "invalid", "no_response", "unsupported"],
        )
        for source in ("dashboard", "counters", "poe_config", "poe_status")
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: SwitchEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Register all switch and port sensors once, including temporarily missing fields."""
    device_sensors, port_sensors = DEVICE_SENSORS, PORT_SENSORS
    if entry.data.get("model", MODEL) == GS_MODEL:
        device_sensors, port_sensors = GS_DEVICE_SENSORS, GS_PORT_SENSORS
    entities = [NetgearSensor(entry, description) for description in device_sensors]
    entities.extend(
        NetgearSensor(entry, description, port)
        for port in sorted(PORTS)
        for description in port_sensors
    )
    async_add_entities(entities)


class NetgearSensor(NetgearEntity, SensorEntity):
    """A NETGEAR sensor backed by the shared coordinator."""

    @property
    def native_value(self) -> str | int | float | None:
        value = self.coordinator.data.values.get(self._key)
        if self._key.startswith("read.") and value == "unavailable":
            # "unavailable" is a reserved entity state in Home Assistant.
            return "no_response"
        return value
