"""Verify HA platform registration and per-field availability without hardware."""

import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import EntityCategory, UnitOfDataRate, UnitOfInformation

from custom_components.netgear_ms108eup import binary_sensor, sensor, switch


class EntityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        snapshot = SimpleNamespace(
            values={
                "device.firmware": "1.0.2.9",
                "port.1.link": False,
                "port.2.link": True,
                "port.1.rx_bytes": 0,
                "read.poe_status": "unavailable",
            },
            firmware="1.0.2.9",
            mac=None,
            serial=None,
        )
        self.coordinator = SimpleNamespace(data=snapshot, last_update_success=True)
        entry = SimpleNamespace(
            runtime_data=self.coordinator, unique_id="switch-a", entry_id="test", title="Switch A",
            data={},
        )
        self.sensors, self.flags, self.switches = [], [], []
        await sensor.async_setup_entry(None, entry, self.sensors.extend)
        await binary_sensor.async_setup_entry(None, entry, self.flags.extend)
        await switch.async_setup_entry(None, entry, self.switches.extend)
        self.by_id = {entity.unique_id: entity for entity in self.sensors + self.flags + self.switches}

    def test_inventory_and_device(self):
        self.assertEqual(len(self.sensors), 194)
        self.assertEqual(len(self.flags), 36)
        self.assertEqual(len(self.switches), 2)
        self.assertEqual(len(self.by_id), 232)
        for entity in self.by_id.values():
            self.assertEqual(entity.device_info["identifiers"], {("netgear_ms108eup", "switch-a")})
            self.assertEqual(entity.device_info["model"], "MS108EUP")
            self.assertEqual(entity.device_info["sw_version"], "1.0.2.9")
            self.assertFalse(entity.should_poll)
        link = self.by_id["switch-a:port.1.link"]
        self.assertEqual(link.device_class, BinarySensorDeviceClass.CONNECTIVITY)
        self.assertEqual(link.translation_placeholders, {"port": "1"})

    async def test_gs108tv3_port_inventory(self):
        snapshot = SimpleNamespace(
            values={
                "port.8.link": True, "port.8.speed_mbit_s": 1000, "port.8.rx_bytes": 0,
                "port.8.crc_packets": 0, "port.8.duplex": "half", "port.8.rx_mbit_s": 0.0,
                "switch.uptime_s": 86400, "switch.links_up": 1, "device.firmware": None,
            },
            firmware=None, mac="02:00:00:00:00:08", serial=None,
        )
        entry = SimpleNamespace(
            data={"model": "GS108Tv3"},
            runtime_data=SimpleNamespace(data=snapshot, last_update_success=True),
            unique_id="switch-b", entry_id="gs-entry", title="Switch B",
        )
        sensors, flags, controls = [], [], []
        await sensor.async_setup_entry(None, entry, sensors.extend)
        await binary_sensor.async_setup_entry(None, entry, flags.extend)
        await switch.async_setup_entry(None, entry, controls.extend)
        self.assertEqual((len(sensors), len(flags), len(controls)), (61, 8, 0))
        expected = {
            f"switch-b:port.{port}.{key}" for port in range(1, 9)
            for key in (
                "link", "speed_mbit_s", "rx_bytes", "tx_bytes",
                "rx_mbit_s", "tx_mbit_s", "duplex", "crc_packets",
            )
        }
        expected.update(
            f"switch-b:{key}" for key in (
                "switch.uptime_s", "switch.links_up", "device.firmware",
                "switch.rx_mbit_s", "switch.tx_mbit_s",
            )
        )
        entities = {entity.unique_id: entity for entity in sensors + flags}
        self.assertEqual(set(entities), expected)
        for entity in entities.values():
            self.assertEqual(entity.device_info["model"], "GS108Tv3")
            self.assertEqual(entity.device_info["identifiers"], {("netgear_ms108eup", "switch-b")})
            self.assertIsNone(entity.device_info.get("sw_version"))
        self.assertTrue(entities["switch-b:port.8.link"].is_on)
        self.assertEqual(entities["switch-b:port.8.rx_bytes"].native_value, 0)
        self.assertEqual(entities["switch-b:port.8.speed_mbit_s"].native_value, 1000)
        self.assertFalse(entities["switch-b:port.8.tx_bytes"].available)
        crc = entities["switch-b:port.8.crc_packets"]
        self.assertTrue(crc.available)
        self.assertEqual(crc.native_value, 0)
        self.assertEqual(crc.state_class, SensorStateClass.TOTAL_INCREASING)
        self.assertFalse(entities["switch-b:port.7.crc_packets"].available)
        duplex = entities["switch-b:port.8.duplex"]
        self.assertEqual(duplex.device_class, SensorDeviceClass.ENUM)
        self.assertEqual(duplex.native_value, "half")
        self.assertFalse(entities["switch-b:port.7.duplex"].available)
        self.assertTrue(entities["switch-b:port.8.rx_mbit_s"].available)
        self.assertFalse(entities["switch-b:port.8.tx_mbit_s"].available)
        self.assertEqual(entities["switch-b:switch.uptime_s"].native_value, 86400)
        self.assertEqual(entities["switch-b:switch.links_up"].native_value, 1)
        for key in ("switch.rx_mbit_s", "switch.tx_mbit_s", "port.8.rx_mbit_s", "port.8.tx_mbit_s"):
            rate = entities[f"switch-b:{key}"]
            self.assertEqual(rate.device_class, SensorDeviceClass.DATA_RATE)
            self.assertEqual(rate.native_unit_of_measurement, UnitOfDataRate.MEGABITS_PER_SECOND)
            self.assertEqual(rate.suggested_display_precision, 2)
        self.assertFalse(entities["switch-b:device.firmware"].available)
        snapshot.values["device.firmware"] = "7.0.9.11"
        self.assertEqual(entities["switch-b:device.firmware"].native_value, "7.0.9.11")

    def test_controls_share_the_readings_with_existing_led_sensors(self):
        for key in ("switch.port_leds", "switch.power_led"):
            led = self.by_id[f"switch-a:{key}:control"]
            status = self.by_id[f"switch-a:{key}"]
            self.assertEqual(led.entity_category, EntityCategory.CONFIG)
            self.assertFalse(led.available)
            self.assertIsNone(led.is_on)
            for value in (False, True):
                self.coordinator.data.values[key] = value
                self.assertTrue(led.available)
                self.assertIs(led.is_on, value)
                self.assertIs(status.is_on, value)

    def test_missing_fields_offline_and_zero_are_distinct(self):
        link = self.by_id["switch-a:port.1.link"]
        self.assertTrue(link.available)
        self.assertFalse(link.is_on)
        received = self.by_id["switch-a:port.1.rx_bytes"]
        self.assertEqual(received.native_value, 0)
        self.assertTrue(received.available)
        self.assertEqual(received.device_class, SensorDeviceClass.DATA_SIZE)
        self.assertEqual(received.state_class, SensorStateClass.TOTAL_INCREASING)
        self.assertEqual(received.native_unit_of_measurement, UnitOfInformation.BYTES)

        power = self.by_id["switch-a:port.1.poe_power_w"]
        self.assertFalse(power.available)
        status = self.by_id["switch-a:read.poe_status"]
        self.assertTrue(status.available)
        self.assertEqual(status.native_value, "no_response")
        self.coordinator.data.values["port.1.poe_power_w"] = 4.5
        self.assertTrue(power.available)
        self.assertEqual(power.native_value, 4.5)

        self.coordinator.last_update_success = False
        self.assertFalse(any(entity.available for entity in self.by_id.values()))

    def test_every_registered_entity_and_enum_is_translated(self):
        component = Path(sensor.__file__).parent
        for name in ("strings.json", "translations/en.json", "translations/ru.json", "translations/pl.json"):
            translations = json.loads((component / name).read_text(encoding="utf-8"))["entity"]
            for platform, entities in (
                ("sensor", self.sensors), ("binary_sensor", self.flags), ("switch", self.switches),
            ):
                for entity in entities:
                    with self.subTest(file=name, key=entity.translation_key):
                        translation = translations[platform][entity.translation_key]
                        translation["name"].format(**entity.translation_placeholders)
                        if entity.device_class == SensorDeviceClass.ENUM:
                            self.assertEqual(set(entity.options), set(translation["state"]))
