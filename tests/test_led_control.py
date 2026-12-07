"""Verify dashboard identity and coordinator state for an LED configuration change."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from homeassistant.exceptions import HomeAssistantError

from custom_components.netgear_ms108eup.client import NetgearError
from custom_components.netgear_ms108eup.coordinator import SwitchConnection, SwitchCoordinator, _read_led
from custom_components.netgear_ms108eup.data import DataError, Snapshot


PORT_LEDS = "switch.port_leds"
DASHBOARD = (
    b"<div><p>Firmware Version</p><p>1.0.2.9</p><p>Model Number</p><p>MS108EUP</p>"
    b"<p>Serial Number</p><p>SWTEST01</p></div>"
    b'<input type="checkbox" name="pwrLedStatus" checked>'
    b'<input type="checkbox" name="portLedStatus">'
)


class LEDControlTests(unittest.IsolatedAsyncioTestCase):
    def test_dashboard_identity_firmware_and_independent_fields(self):
        state = lambda body: _read_led(body, key=PORT_LEDS, expected_id="serial-SWTEST01")
        self.assertFalse(state(DASHBOARD))
        self.assertTrue(_read_led(DASHBOARD, key="switch.power_led", expected_id=None))
        for invalid in (
            DASHBOARD.replace(b"1.0.2.9", b"1.0.1.1"),
            DASHBOARD.replace(b"SWTEST01", b"SWTEST02"),
            DASHBOARD.replace(b"portLedStatus", b"unrelated"),
            DASHBOARD + b'<input type="checkbox" name="portLedStatus" checked>',
        ):
            with self.subTest(page=invalid), self.assertRaises(DataError):
                state(invalid)

    async def test_publish_only_verified_values(self):
        original = Snapshot({PORT_LEDS: False, "switch.power_led": True}, "1.0.2.9", None, "SWTEST01")
        client = SimpleNamespace(async_set_led=AsyncMock())
        coordinator = SimpleNamespace(
            connection=Mock(spec=SwitchConnection, client=client), _io_lock=asyncio.Lock(),
            config_entry=SimpleNamespace(unique_id=None), data=original,
            async_set_updated_data=Mock(), async_request_refresh=AsyncMock(),
        )
        await SwitchCoordinator.async_set_led(coordinator, PORT_LEDS, True)
        key, enabled, read_state = client.async_set_led.await_args.args
        self.assertEqual((key, enabled), (PORT_LEDS, True))
        self.assertFalse(read_state(DASHBOARD))
        with self.assertRaises(DataError):
            read_state(DASHBOARD.replace(b"SWTEST01", b"SWTEST02"))
        confirmed = coordinator.async_set_updated_data.call_args.args[0]
        self.assertEqual(confirmed.values, {PORT_LEDS: True, "switch.power_led": True})
        self.assertFalse(original.values[PORT_LEDS])

        coordinator.async_set_updated_data.reset_mock()
        client.async_set_led.side_effect = NetgearError("Switch did not confirm the LED setting")
        with self.assertRaises(HomeAssistantError):
            await SwitchCoordinator.async_set_led(coordinator, PORT_LEDS, True)
        coordinator.async_set_updated_data.assert_not_called()
        coordinator.async_request_refresh.assert_awaited_once()
