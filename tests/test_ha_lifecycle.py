"""Exercise the integration through Home Assistant, replacing only the switch read."""

from dataclasses import replace
from unittest.mock import patch

import pytest

from homeassistant.config_entries import ConfigEntryState, SOURCE_REAUTH, SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.netgear_ms108eup.binary_sensor import DEVICE_BINARY_SENSORS, PORT_BINARY_SENSORS
from custom_components.netgear_ms108eup.client import AuthenticationError
from custom_components.netgear_ms108eup.const import DOMAIN, GS_MODEL, MODEL
from custom_components.netgear_ms108eup.coordinator import SwitchConnection
from custom_components.netgear_ms108eup.data import Snapshot
from custom_components.netgear_ms108eup.sensor import DEVICE_SENSORS, PORT_SENSORS

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("enable_custom_integrations")]

CONFIG = {
    "host": "https://switch.example.invalid",
    "password": "example-password",
    "verify_ssl": True,
}


@pytest.fixture
def switch_read():
    snapshot = Snapshot(
        values={
            "device.firmware": "1.0.2.9",
            "switch.links_up": 1,
            "switch.port_leds": True,
            "switch.power_led": False,
            "port.1.link": True,
            "port.2.link": False,
            "port.1.poe_power_w": 12,
            "read.dashboard": "accepted",
        },
        firmware="1.0.2.9",
        mac=None,
        serial=None,
    )
    with patch.object(SwitchConnection, "async_read", return_value=snapshot) as read:
        yield read


async def submit_config(hass, config=CONFIG, model=MODEL):
    form = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert form["type"] is FlowResultType.FORM
    form = await hass.config_entries.flow.async_configure(form["flow_id"], {"model": model})
    assert form["step_id"] == ("gs108tv3" if model == GS_MODEL else "ms108eup")
    result = await hass.config_entries.flow.async_configure(form["flow_id"], config)
    await hass.async_block_till_done()
    return result


def registry_by_key(hass, entry):
    registry = er.async_get(hass)
    return {
        row.unique_id: row
        for row in er.async_entries_for_config_entry(registry, entry.entry_id)
    }


async def test_setup_entities_and_reload(hass, switch_read):
    result = await submit_config(hass)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    switch_read.assert_awaited_once()

    identifier = entry.unique_id or entry.entry_id
    keys = {desc.key for desc in (*DEVICE_SENSORS, *DEVICE_BINARY_SENSORS)}
    keys.update(
        f"port.{port}.{desc.key}"
        for port in range(1, 9)
        for desc in (*PORT_SENSORS, *PORT_BINARY_SENSORS)
    )
    keys.update(("switch.port_leds:control", "switch.power_led:control"))
    entities = registry_by_key(hass, entry)
    assert set(entities) == {f"{identifier}:{key}" for key in keys}
    device_ids = {row.device_id for row in entities.values()}
    assert len(device_ids) == 1
    device = dr.async_get(hass).async_get(device_ids.pop())
    assert device.model == "MS108EUP"
    assert device.sw_version == "1.0.2.9"
    for key, expected in {
        "port.1.link": "on",
        "port.2.link": "off",
        "port.3.link": "unavailable",
        "switch.links_up": "1",
        "switch.port_leds:control": "on",
        "switch.power_led:control": "off",
        "switch.port_leds": "on",
        "switch.power_led": "off",
        "read.dashboard": "accepted",
    }.items():
        state = hass.states.get(entities[f"{identifier}:{key}"].entity_id)
        assert state is not None and state.state == expected

    duplicate = await submit_config(hass, {**CONFIG, "host": CONFIG["host"] + "/"})
    assert duplicate["type"] is FlowResultType.ABORT
    switch_read.assert_awaited_once()
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
    # A v0.2.0 entry predates model selection. Keep the same device and entity IDs.
    hass.config_entries.async_update_entry(entry, data={k: v for k, v in entry.data.items() if k != "model"})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    reloaded = registry_by_key(hass, entry)
    assert {key: row.entity_id for key, row in reloaded.items()} == {
        key: row.entity_id for key, row in entities.items()
    }
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_two_models_with_distinct_entities_and_snmp_reconfigure(hass, switch_read):
    from custom_components.netgear_ms108eup.gs108tv3 import Gs108tConnection

    ms_entry = (await submit_config(hass))["result"]
    config = {"host": "GS.example.invalid", "port": 1161, "community": "example-read"}
    snapshot = Snapshot(
        values={
            "port.1.link": True,
            "port.1.duplex": "full",
            "port.1.crc_packets": 0,
            "switch.uptime_s": 100,
            "switch.links_up": 1,
            "device.firmware": "7.1.1.17",
        },
        firmware="7.1.1.17", mac="02:00:00:ab:cd:01", serial=None,
    )
    with patch.object(Gs108tConnection, "async_read", return_value=snapshot) as read:
        result = await submit_config(hass, config, model=GS_MODEL)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        entry = result["result"]
        read.assert_awaited_once()
        assert entry.data == {**config, "host": "gs.example.invalid", "model": GS_MODEL}
        assert entry.state is ms_entry.state is ConfigEntryState.LOADED
        registry = registry_by_key(hass, entry)
        keys = {
            f"port.{port}.{key}" for port in range(1, 9)
            for key in (
                "link", "speed_mbit_s", "rx_bytes", "tx_bytes",
                "rx_mbit_s", "tx_mbit_s", "duplex", "crc_packets",
            )
        }
        keys.update(("switch.uptime_s", "switch.links_up", "device.firmware", "switch.rx_mbit_s", "switch.tx_mbit_s"))
        assert len(registry) == 69
        assert set(registry) == {f"{entry.unique_id}:{key}" for key in keys}
        for key, expected in {
            "port.1.link": "on",
            "port.1.duplex": "full",
            "port.1.crc_packets": "0",
            "port.2.duplex": "unavailable",
            "port.2.crc_packets": "unavailable",
            "port.1.rx_mbit_s": "unavailable",
            "port.1.tx_mbit_s": "unavailable",
            "switch.uptime_s": "100",
            "switch.links_up": "1",
            "device.firmware": "7.1.1.17",
            "switch.rx_mbit_s": "unavailable",
            "switch.tx_mbit_s": "unavailable",
        }.items():
            state = hass.states.get(registry[f"{entry.unique_id}:{key}"].entity_id)
            assert state is not None and state.state == expected

        rx_id = registry[f"{entry.unique_id}:switch.rx_mbit_s"].entity_id
        tx_id = registry[f"{entry.unique_id}:switch.tx_mbit_s"].entity_id
        port_rx_id = registry[f"{entry.unique_id}:port.1.rx_mbit_s"].entity_id
        port_tx_id = registry[f"{entry.unique_id}:port.1.tx_mbit_s"].entity_id
        for rx, tx in ((0.0, 4.5), (2.5, 0.0)):
            entry.runtime_data.async_set_updated_data(replace(
                snapshot, values={
                    **snapshot.values, "switch.rx_mbit_s": rx, "switch.tx_mbit_s": tx,
                    "port.1.rx_mbit_s": rx / 2, "port.1.tx_mbit_s": tx / 2,
                },
            ))
            await hass.async_block_till_done()
            assert float(hass.states.get(rx_id).state) == rx
            assert float(hass.states.get(tx_id).state) == tx
            assert float(hass.states.get(port_rx_id).state) == rx / 2
            assert float(hass.states.get(port_tx_id).state) == tx / 2

        device_ids = {row.device_id for row in registry.values()}
        assert len(device_ids) == 1
        device = dr.async_get(hass).async_get(device_ids.pop())
        assert device.model == GS_MODEL
        ms_registry = registry_by_key(hass, ms_entry)
        assert len(ms_registry) == 232 and all(row.device_id != device.id for row in ms_registry.values())
        duplicate = await submit_config(hass, config, model=GS_MODEL)
        assert duplicate["reason"] == "already_configured"
        read.assert_awaited_once()

        flow = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        assert flow["step_id"] == "gs_reconfigure"
        updated = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {"host": "[2001:db8::1]", "port": 161}
        )
        await hass.async_block_till_done()
        assert updated["reason"] == "reconfigure_successful"
        assert entry.data["host"] == "2001:db8::1"
        assert entry.data["community"] == config["community"]
        assert {k: v.entity_id for k, v in registry_by_key(hass, entry).items()} == {
            k: v.entity_id for k, v in registry.items()
        }
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_unload(ms_entry.entry_id)


async def test_gs_host_validation_and_unreachable_agent(hass):
    from custom_components.netgear_ms108eup.client import NetgearError
    from custom_components.netgear_ms108eup.gs108tv3 import Gs108tConnection

    config = {"host": "https://switch.example.invalid/ui", "port": 161, "community": "example-read"}
    with patch.object(Gs108tConnection, "async_read", side_effect=NetgearError("No reply")) as read:
        result = await submit_config(hass, config, model=GS_MODEL)
        assert result["errors"] == {"host": "invalid_snmp_host"}
        read.assert_not_called()
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**config, "host": "switch.example.invalid"}
        )
        assert result["errors"] == {"base": "snmp_connection"}
        read.assert_awaited_once()
        assert not hass.config_entries.async_entries(DOMAIN)


async def test_led_services_follow_device_feedback(hass, switch_read):
    entry = (await submit_config(hass))["result"]
    identifier = entry.unique_id or entry.entry_id
    registry = registry_by_key(hass, entry)
    coordinator = entry.runtime_data

    for key, desired in (("switch.port_leds", False), ("switch.power_led", True)):
        entity_id = registry[f"{identifier}:{key}:control"].entity_id
        status_id = registry[f"{identifier}:{key}"].entity_id
        assert entity_id.startswith("switch.")
        assert status_id.startswith("binary_sensor.")
        service = "turn_on" if desired else "turn_off"
        previous = hass.states.get(status_id).state
        with patch.object(coordinator, "async_set_led") as command:
            await hass.services.async_call("switch", service, {"entity_id": entity_id}, blocking=True)
            command.assert_awaited_once_with(key, desired)
            assert hass.states.get(entity_id).state == previous
            command.side_effect = HomeAssistantError("LED change could not be confirmed")
            with pytest.raises(HomeAssistantError, match="could not be confirmed"):
                await hass.services.async_call("switch", service, {"entity_id": entity_id}, blocking=True)
            assert hass.states.get(entity_id).state == previous

        coordinator.async_set_updated_data(
            replace(coordinator.data, values={**coordinator.data.values, key: desired})
        )
        await hass.async_block_till_done()
        expected = "on" if desired else "off"
        assert hass.states.get(entity_id).state == expected
        assert hass.states.get(status_id).state == expected

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_identity_across_addresses(hass, switch_read):
    switch_read.return_value = replace(switch_read.return_value, serial="TEST-001")
    entry = (await submit_config(hass))["result"]
    new_address = {**CONFIG, "host": "https://another-switch.example.invalid"}
    duplicate = await submit_config(hass, new_address)
    assert duplicate["type"] is FlowResultType.ABORT
    assert duplicate["reason"] == "already_configured"

    switch_read.return_value = replace(switch_read.return_value, serial="TEST-002")
    form = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await hass.config_entries.flow.async_configure(form["flow_id"], new_address)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_device"
    assert entry.data["host"] == CONFIG["host"]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_invalid_password_during_configuration(hass, switch_read):
    switch_read.side_effect = AuthenticationError()
    result = await submit_config(hass)
    assert result["type"] is FlowResultType.FORM
    assert "invalid_auth" in result["errors"].values()
    assert not hass.config_entries.async_entries(DOMAIN)
    switch_read.assert_awaited_once()


async def test_password_change_during_poll_starts_reauth(hass, switch_read):
    result = await submit_config(hass)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    switch_read.side_effect = AuthenticationError()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    (flow,) = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == SOURCE_REAUTH
    assert flow["context"]["entry_id"] == entry.entry_id

    switch_read.side_effect = None
    updated = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"password": "changed-example-password"}
    )
    await hass.async_block_till_done()
    assert updated["type"] is FlowResultType.ABORT
    assert updated["reason"] == "reauth_successful"
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["password"] == "changed-example-password"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
    assert await hass.config_entries.async_unload(entry.entry_id)
