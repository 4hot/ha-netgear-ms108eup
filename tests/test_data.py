"""Port projection and rate tests using generated firmware-shaped HTML."""

import unittest

from custom_components.netgear_ms108eup.data import DataError, FirmwareError, Telemetry


def wrap(port, content):
    return f'<div class="port-wrap"><span class="port-number">{port} - Test</span>{content}</div>'


def pages(count=100, uptime="1 hr, 2 mins, 3 secs"):
    dashboard = (
        "<div><p>Firmware Version</p><p>1.0.2.9</p><p>Model Number</p><p>MS108EUP</p>"
        "<p>MAC Address</p><p>02-00-00-00-00-01</p><p>Serial Number</p><p>TEST0001</p></div>"
        f'<div class="text-area timesec"><label>System Uptime</label><span>{uptime}</span></div>'
        '<input type="checkbox" name="dhcpMode" checked><input type="checkbox" name="pwrLedStatus">'
    )
    stats = "<table><tr><th>Bytes Sent</th><th>CRC Error Packets</th><th>Port</th><th>Bytes Received</th></tr>"
    config = '<input name="uninterruptedPoeStatus" type="checkbox" checked><div id="devicesContainer">'
    status = ""
    for port in range(1, 9):
        state = "CONNECTED" if port != 8 else "AVAILABLE"
        connected = " port-connected" if port != 8 else ""
        speed = "2.5G Full" if port != 8 else "No Speed"
        dashboard += wrap(port, (
            f'<span class="status-on-port{connected}">{state}</span><div class="port-status">'
            f'<p class="link-speed-text">{speed}</p><p class="speed-text">Auto</p>'
            '<p class="ingress-text">512 Kbit/s</p><p class="egress-text">No Limit</p>'
            '<p class="flow-text">ON</p></div>'
        ))
        value = count if port != 8 else 0
        stats += f"<tr><td>{2*value}</td><td>{value//10}</td><td>{port}</td><td>{value}</td></tr>"
        config += wrap(port, (
            '<span class="admin-state">Enable</span><span class="Power-Mode-text">802.3at</span>'
            '<p class="port-priority">Low</p><p class="Power-Limit-Type-text">Class</p>'
            '<p class="Power-Limit-text">30.0</p><p class="Detection-Type-text">IEEE802</p>'
            '<p class="Longer-Detection-text">Disable</p>'
        ))
        status += wrap(port, (
            '<span class="Class-text">Class@4@</span><span class="Status-text">Delivering Power</span>'
            '<p>Fault Status</p><p class="Fault-Status-text">No Error</p>'
            '<p>Output Voltage (V)</p><p class="OutputVoltage-text">50.0</p>'
            '<p>Output Current (mA)</p><p class="OutputCurrent-text">150</p>'
            '<p>Output Power (W)</p><p class="OutputPower-text">7.5</p>'
            '<p>Temperature (℃)</p><p class="Temperature-text">40</p>'
        ))
    return {name: body.encode() for name, body in (
        ("dashboard", dashboard), ("counters", stats + "</table>"),
        ("poe_config", config + "</div>"), ("poe_status", status),
    )}


class TelemetryTests(unittest.TestCase):
    def test_complete_port_inventory_and_scaling(self):
        snapshot = Telemetry().parse(pages())
        values = snapshot.values
        self.assertEqual(len(values), 230)
        self.assertEqual(snapshot.mac, "02:00:00:00:00:01")
        self.assertEqual(snapshot.serial, "TEST0001")
        self.assertEqual(values["switch.links_up"], 7)
        self.assertEqual(values["switch.uptime_s"], 3723)
        self.assertTrue(values["switch.dhcp"])
        self.assertFalse(values["switch.power_led"])
        self.assertIsNone(values["switch.port_leds"])
        self.assertTrue(values["switch.uninterrupted_poe"])
        self.assertEqual(values["switch.poe_power_w"], 60.0)
        self.assertFalse(values["port.8.link"])
        self.assertIsNone(values["port.8.speed_mbit_s"])
        expected = {
            "link": True, "speed_mbit_s": 2500, "duplex": "full", "configured_speed": "Auto",
            "ingress_limit": "512 Kbit/s", "egress_limit": "No Limit", "flow_control": True,
            "poe_admin": True, "poe_mode": "802.3at", "poe_limit_type": "class", "poe_limit_w": 30,
            "poe_priority": "low", "poe_detection": "IEEE802", "poe_long_detection": False,
            "poe_delivery": "delivering", "poe_class": 4, "poe_fault": "none", "poe_power_w": 7.5,
            "poe_voltage_v": 50, "poe_current_a": 0.15, "poe_temperature_c": 40,
            "rx_bytes": 100, "tx_bytes": 200, "crc_packets": 10,
            "rx_mbit_s": None, "tx_mbit_s": None, "crc_delta": None,
        }
        for key, value in expected.items():
            with self.subTest(key=key):
                self.assertEqual(values["port.2." + key], value)

    def test_partial_pages_and_bad_fields_do_not_stale(self):
        telemetry = Telemetry()
        telemetry.parse(pages())
        invalid = pages()
        invalid["counters"] = invalid["counters"].replace(b"<td>8</td>", b"<td>7</td>")
        invalid["poe_status"] = invalid["poe_status"].replace(
            b"Output Current (mA)", b"Output Current (A)"
        ).replace(b"No Error", b"Power Denied").replace(b">7.5<", b"><", 1)
        del invalid["poe_config"]
        values = telemetry.parse(invalid, unsupported={"poe_config"}).values
        self.assertEqual(values["read.counters"], "invalid")
        self.assertEqual(values["read.poe_config"], "unsupported")
        self.assertEqual(values["read.poe_status"], "accepted")
        for key in ("port.1.rx_bytes", "port.1.poe_current_a", "port.1.poe_admin", "switch.poe_power_w"):
            self.assertIsNone(values[key])
        self.assertEqual(values["port.1.poe_fault"], "power_denied")
        self.assertEqual(values["port.2.poe_power_w"], 7.5)

    def test_exact_delta_reset_interval_and_session_change(self):
        t = Telemetry()
        count = 2**53 + 1
        t.parse(pages(count), tick=10)
        values = t.parse(pages(count+100), tick=20).values
        self.assertEqual(values["port.1.rx_bytes"], count+100)
        self.assertAlmostEqual(values["port.1.rx_mbit_s"], .00008)
        self.assertEqual(values["port.1.crc_delta"], 10)
        self.assertAlmostEqual(values["switch.tx_mbit_s"], 7 * .00016)
        self.assertIsNone(t.parse(pages(100), tick=30).values["port.1.rx_mbit_s"])
        self.assertIsNone(t.parse(pages(200), tick=40, generation=2).values["port.1.rx_mbit_s"])
        self.assertIsNone(t.parse(pages(300), tick=400, generation=2).values["port.1.rx_mbit_s"])
        reboot = pages(500, uptime="0 hrs, 0 mins, 14 secs")
        self.assertIsNone(t.parse(reboot, tick=420, generation=2).values["port.1.rx_mbit_s"])

    def test_unknown_enums_identity_and_missing_pages(self):
        raw = pages()
        raw["dashboard"] = raw["dashboard"].replace(b"CONNECTED", b"unsupported").replace(
            b"TEST0001", b"XXXXXXXXXXXX"
        ).replace(b"02-00-00-00-00-01", b"ff:ff:ff:ff:ff:ff")
        del raw["poe_status"]
        state = Telemetry().parse(raw)
        self.assertIsNone(state.mac)
        self.assertIsNone(state.serial)
        self.assertIsNone(state.values["port.1.link"])
        self.assertIsNone(state.values["switch.links_up"])
        self.assertEqual(state.values["read.poe_status"], "unavailable")

    def test_firmware_and_model_are_independently_validated(self):
        raw = pages()
        for search, replacement, error in (
            (b"1.0.2.9", b"1.0.3.0", FirmwareError),
            (b"MS108EUP", b"MS308E", DataError),
            (b"8 - Test", b"1 - Test", DataError),
        ):
            with self.subTest(search=search), self.assertRaises(error):
                Telemetry().parse({"dashboard": raw["dashboard"].replace(search, replacement)})
        with self.assertRaises(DataError):
            Telemetry().parse({})

    def test_reviewed_temperature_encoding_and_unknown_enums(self):
        raw = pages()
        raw["poe_status"] = raw["poe_status"].replace(
            "℃".encode(), "℃".encode().decode("latin1").encode()
        ).replace(b"No Error", b"unrecognized").replace(b"Delivering Power", b"new state")
        values = Telemetry().parse(raw).values
        self.assertEqual(values["port.1.poe_temperature_c"], 40)
        self.assertIsNone(values["port.1.poe_fault"])
        self.assertIsNone(values["port.1.poe_delivery"])
