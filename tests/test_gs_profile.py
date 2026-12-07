"""Exercise the GS108Tv3 IF-MIB profile with a simulated 17-interface device."""

import unittest
from unittest.mock import patch

from custom_components.netgear_ms108eup import gs108tv3 as gs
from custom_components.netgear_ms108eup.client import UnsupportedModel
from custom_components.netgear_ms108eup.data import DataError


class FixtureTransport:
    def __init__(self):
        self.gets = []
        self.walks = []
        self.tick = 100.0
        self.batch_offsets = {}
        self.values = {
            gs.SYS_DESCR: b"NETGEAR GS108Tv3 8-Port Gigabit Smart Managed Pro Switch",
            gs.SYS_UPTIME: 12345,
            gs.BRIDGE_ADDRESS: bytes.fromhex("020000000001"),
            f"{gs.ENT_CLASS}.21": 3,
            f"{gs.ENT_CLASS}.1": 9,
            f"{gs.ENT_MODEL}.21": b"GS108Tv3",
            f"{gs.ENT_SOFTWARE}.21": b"7.0.8.4",
            f"{gs.ENT_SOFTWARE}.1": b"7.9.9.9",
            f"{gs.ENT_SERIAL}.21": b"SW000123",
        }
        # Nine logical interfaces occupy the low indices: index is not port number.
        for index in range(1, 10):
            self.values[f"{gs.IF_TYPE}.{index}"] = 135
            self.values[f"{gs.IF_NAME}.{index}"] = b"VLAN1"
            self.values[f"{gs.IF_OPER}.{index}"] = 1
        self.ports = dict(zip(range(1, 9), (34, 28, 22, 38, 21, 12, 14, 33)))
        for port, index in self.ports.items():
            self.values.update({
                f"{gs.IF_TYPE}.{index}": 6,
                f"{gs.IF_NAME}.{index}": f"GigabitEthernet{port}".encode(),
                f"{gs.IF_DESCR}.{index}": f"g{port}".encode(),
                f"{gs.IF_OPER}.{index}": 1 if port < 8 else 2,
                f"{gs.HIGH_SPEED}.{index}": 1000,
                f"{gs.HC_RX}.{index}": 2**40 + port,
                f"{gs.HC_TX}.{index}": port - 1,
                f"{gs.DUPLEX_STATUS}.{index}": 3,
                f"{gs.FCS_ERRORS}.{index}": port - 1,
            })

    async def get(self, oids, *, received_at=None):
        self.gets.append(oids)
        if received_at is not None:
            for position, oid in enumerate(oids):
                if oid in self.values:
                    received_at[oid] = self.tick + self.batch_offsets.get(position // 12, 0)
        return {oid: self.values[oid] for oid in oids if oid in self.values}

    async def walk(self, root):
        self.walks.append(root)
        return {
            int(oid.removeprefix(root + ".")): value
            for oid, value in self.values.items() if oid.startswith(root + ".")
        }


class GsProfileTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.transport = FixtureTransport()
        with patch.object(gs, "GsSnmpTransport", return_value=self.transport):
            self.connection = gs.Gs108tConnection(
                None, {"host": "switch.example.invalid", "community": "example"}
            )

    async def test_full_profile_and_chassis(self):
        snap = await self.connection.async_read()
        self.assertEqual((snap.serial, snap.mac, snap.firmware), ("SW000123", "02:00:00:00:00:01", "7.0.8.4"))
        expected = {
            f"port.{port}.{field}" for port in range(1, 9)
            for field in ("link", "speed_mbit_s", "duplex", "crc_packets",
                          "rx_bytes", "tx_bytes", "rx_mbit_s", "tx_mbit_s")
        }
        self.assertEqual(snap.values.keys(), expected | {
            "device.firmware", "switch.uptime_s", "switch.links_up", "switch.rx_mbit_s", "switch.tx_mbit_s",
        })
        self.assertEqual(snap.values["device.firmware"], snap.firmware)
        self.assertEqual(snap.values["switch.uptime_s"], 123)
        self.assertEqual(snap.values["switch.links_up"], 7)
        self.assertEqual(snap.values["port.2.speed_mbit_s"], 1000)
        self.assertIs(snap.values["port.8.link"], False)
        self.assertIsNone(snap.values["port.8.speed_mbit_s"])
        self.assertEqual(snap.values["port.7.rx_bytes"], 2**40 + 7)
        self.assertEqual(snap.values["port.1.tx_bytes"], 0)
        self.assertFalse(any("led" in key or "poe" in key for key in snap.values))

    async def test_duplex_and_cumulative_fcs_by_physical_ifindex(self):
        values = self.transport.values
        indices = self.transport.ports
        for port, duplex in ((2, 2), (3, 1), (4, 9)):
            values[f"{gs.DUPLEX_STATUS}.{indices[port]}"] = duplex
        del values[f"{gs.DUPLEX_STATUS}.{indices[5]}"]
        values[f"{gs.IF_OPER}.{indices[6]}"] = 4  # Unknown link, stale full duplex.
        values[f"{gs.FCS_ERRORS}.{indices[2]}"] = 2**32 - 1
        values[f"{gs.FCS_ERRORS}.{indices[3]}"] = 2**32
        values[f"{gs.FCS_ERRORS}.{indices[4]}"] = -1
        del values[f"{gs.FCS_ERRORS}.{indices[5]}"]
        values[f"{gs.FCS_ERRORS}.{indices[6]}"] = b"12"
        values[f"{gs.FCS_ERRORS}.1"] = 123456  # Logical interface, unrelated to port 1.

        snap = await self.connection.async_read()
        self.assertEqual(
            [snap.values[f"port.{port}.duplex"] for port in range(1, 9)],
            ["full", "half", None, None, None, None, "full", None],
        )
        self.assertEqual(
            [snap.values[f"port.{port}.crc_packets"] for port in range(1, 9)],
            [0, 2**32 - 1, None, None, None, None, 6, 7],
        )

    async def test_partial_columns_renumbering_and_fallbacks(self):
        values = self.transport.values
        index = self.transport.ports[2]
        del values[f"{gs.HIGH_SPEED}.{index}"]
        values[f"{gs.IF_SPEED}.{index}"] = 100_000_000
        del values[f"{gs.IF_NAME}.{index}"]
        del values[f"{gs.HC_RX}.{index}"]
        values[f"{gs.IF_OPER}.{self.transport.ports[7]}"] = 4
        snap = await self.connection.async_read()
        self.assertEqual(snap.values["port.2.speed_mbit_s"], 100)
        self.assertIsNone(snap.values["port.2.rx_bytes"])
        self.assertIsNone(snap.values["port.7.link"])
        self.assertIsNone(snap.values["switch.links_up"])

        # Hardware may expose a new index after a reboot; don't reuse an old port map.
        for column in (gs.IF_TYPE, gs.IF_NAME, gs.IF_DESCR, gs.HC_RX, gs.IF_OPER):
            old = f"{column}.{self.transport.ports[3]}"
            values[f"{column}.57"] = values.pop(old)
        values[f"{gs.HC_RX}.57"] = 84
        values[f"{gs.DUPLEX_STATUS}.57"] = 2
        values[f"{gs.FCS_ERRORS}.57"] = 15
        remapped = (await self.connection.async_read()).values
        self.assertEqual(remapped["port.3.rx_bytes"], 84)
        self.assertEqual(remapped["port.3.duplex"], "half")
        self.assertEqual(remapped["port.3.crc_packets"], 15)

    async def test_missing_optional_system_fields_and_interfaces(self):
        for key in (gs.BRIDGE_ADDRESS, gs.SYS_UPTIME, f"{gs.ENT_SOFTWARE}.21", f"{gs.ENT_SERIAL}.21"):
            del self.transport.values[key]
        self.transport.values[f"{gs.IF_TYPE}.{self.transport.ports[1]}"] = 24
        snap = await self.connection.async_read()
        self.assertEqual((snap.serial, snap.firmware, snap.mac), (None, None, None))
        self.assertIsNone(snap.values["device.firmware"])
        self.assertIsNone(snap.values["switch.links_up"])
        self.assertIsNone(snap.values["switch.uptime_s"])
        self.assertIsNone(snap.values["port.1.rx_bytes"])
        self.assertIs(snap.values["port.2.link"], True)

    async def test_rejects_wrong_model_vendor_and_ambiguous_mapping(self):
        self.transport.values[gs.SYS_DESCR] = b"GS108Tv30"
        self.transport.values[f"{gs.ENT_MODEL}.21"] = b"GS108E"
        with self.assertRaises(UnsupportedModel):
            await self.connection.async_read()
        self.transport.values[f"{gs.ENT_MODEL}.21"] = b"GS108Tv3"
        self.transport.values[gs.SYS_OBJECT_ID] = "1.3.6.1.4.1.45260.1"
        with self.assertRaises(UnsupportedModel):
            await self.connection.async_read()
        del self.transport.values[gs.SYS_OBJECT_ID]
        self.transport.values[f"{gs.IF_NAME}.{self.transport.ports[3]}"] = b"g2"
        with self.assertRaises(DataError):
            await self.connection.async_read()

    async def test_chassis_identity_when_description_generic(self):
        self.transport.values[gs.SYS_DESCR] = b"Ethernet Switch"
        self.assertEqual((await self.connection.async_read()).serial, "SW000123")

    async def test_local_lldp_model_when_chassis_table_is_missing(self):
        self.transport.values[gs.SYS_DESCR] = b"NETGEAR Gigabit Smart Switch"
        del self.transport.values[f"{gs.ENT_CLASS}.21"]
        self.transport.values[gs.LLDP_LOCAL_DESCRIPTION] = b"GS108Tv3 8-Port Gigabit Smart Managed Pro Switch"
        self.assertIs((await self.connection.async_read()).values["port.1.link"], True)
        self.transport.values[gs.LLDP_LOCAL_DESCRIPTION] = b"GS108Tv2"
        with self.assertRaises(UnsupportedModel):
            await self.connection.async_read()

    async def rates_at(self, tick):
        self.transport.tick = tick
        snap = await self.connection.async_read()
        return snap.values["switch.rx_mbit_s"], snap.values["switch.tx_mbit_s"]

    async def test_late_packet_only_changes_its_own_ports_measurement_interval(self):
        values = self.transport.values
        first, seventh = self.transport.ports[1], self.transport.ports[7]
        self.assertEqual(await self.rates_at(100), (None, None))
        packet = self.transport.gets[-1].index(f"{gs.HC_TX}.{seventh}") // 12
        self.transport.batch_offsets[packet] = 5.0
        # Port 1's packet arrives at 110 and port 7's at 115.
        values[f"{gs.HC_RX}.{first}"] += 12_500_000
        values[f"{gs.HC_TX}.{seventh}"] += 15_000_000
        self.assertEqual(await self.rates_at(110), (10, 8))
        self.transport.batch_offsets.clear()
        # Both packets now arrive at 120, i.e. after 10 and 5 seconds respectively.
        values[f"{gs.HC_RX}.{first}"] += 12_500_000
        values[f"{gs.HC_TX}.{seventh}"] += 5_000_000
        self.assertEqual(await self.rates_at(120), (10, 8))

    async def test_aggregate_rates_use_elapsed_time_only_for_physical_ports(self):
        values = self.transport.values
        first, second = self.transport.ports[1], self.transport.ports[2]
        del values[f"{gs.HIGH_SPEED}.{first}"]  # Link is up, negotiated speed unavailable.
        self.assertEqual(await self.rates_at(100), (None, None))
        values[f"{gs.HC_RX}.{first}"] += 10_000_000
        values[f"{gs.HC_RX}.{second}"] += 5_000_000
        values[f"{gs.HC_TX}.{second}"] += 7_500_000
        values[f"{gs.HC_RX}.1"] = 2**43  # Extra logical interface must not affect totals.
        self.assertEqual(await self.rates_at(110), (12, 6))
        self.assertEqual(await self.rates_at(113), (0, 0))  # Includes idle, disconnected port 8.

    async def test_per_port_rates_survive_another_ports_missing_tx(self):
        first, second = self.transport.ports[1], self.transport.ports[2]
        baseline = (await self.connection.async_read()).values
        for port in range(1, 9):
            self.assertIsNone(baseline[f"port.{port}.rx_mbit_s"])
            self.assertIsNone(baseline[f"port.{port}.tx_mbit_s"])
        self.transport.tick += 10
        self.transport.values[f"{gs.HC_RX}.{first}"] += 7_500_000
        self.transport.values[f"{gs.HC_TX}.{first}"] += 2_500_000
        self.transport.values[f"{gs.HC_RX}.{second}"] += 5_000_000
        del self.transport.values[f"{gs.HC_TX}.{second}"]
        observed = (await self.connection.async_read()).values
        self.assertEqual(
            [observed[f"port.{port}.rx_mbit_s"] for port in range(1, 9)],
            [6, 4, 0, 0, 0, 0, 0, 0],
        )
        self.assertEqual(
            [observed[f"port.{port}.tx_mbit_s"] for port in range(1, 9)],
            [2, None, 0, 0, 0, 0, 0, 0],
        )
        self.assertEqual(observed["switch.rx_mbit_s"], 10)
        self.assertIsNone(observed["switch.tx_mbit_s"])

    async def test_missing_counter_or_implausible_jump_invalidates_only_its_direction(self):
        values = self.transport.values
        index = self.transport.ports[1]
        self.assertEqual(await self.rates_at(100), (None, None))
        original = values.pop(f"{gs.HC_TX}.{index}")
        values[f"{gs.HC_RX}.{index}"] += 5_000_000
        self.assertEqual(await self.rates_at(110), (4, None))
        values[f"{gs.HC_TX}.{index}"] = original
        self.assertEqual(await self.rates_at(120), (0, None))
        values[f"{gs.HC_RX}.{index}"] += 10_000_000_000
        self.assertEqual(await self.rates_at(130), (None, 0))
        values[f"{gs.HC_RX}.{index}"] = 0  # Device reset only this counter.
        self.assertEqual(await self.rates_at(140), (None, 0))
        self.assertEqual(await self.rates_at(150), (0, 0))

    async def test_discontinuity_ifindex_reboot_outage_and_reference_gap(self):
        values = self.transport.values
        index = self.transport.ports[3]
        values[f"{gs.DISCONTINUITY_TIME}.{index}"] = 0
        self.assertEqual(await self.rates_at(100), (None, None))
        self.assertEqual(await self.rates_at(110), (0, 0))
        values[f"{gs.DISCONTINUITY_TIME}.{index}"] = 100
        self.assertEqual(await self.rates_at(120), (None, None))
        self.assertEqual(await self.rates_at(130), (0, 0))

        for column in (gs.IF_TYPE, gs.IF_NAME, gs.IF_DESCR, gs.HC_RX, gs.HC_TX,
                       gs.IF_OPER, gs.HIGH_SPEED, gs.DISCONTINUITY_TIME):
            values[f"{column}.57"] = values.pop(f"{column}.{index}")
        self.assertEqual(await self.rates_at(140), (None, None))
        self.assertEqual(await self.rates_at(150), (0, 0))
        values[gs.SYS_UPTIME] = 50
        self.assertEqual(await self.rates_at(160), (None, None))
        self.assertEqual(await self.rates_at(170), (0, 0))

        with patch.object(self.transport, "get", side_effect=UnsupportedModel("fixture")):
            with self.assertRaises(UnsupportedModel):
                await self.rates_at(180)
        self.assertEqual(await self.rates_at(190), (None, None))
        self.assertEqual(await self.rates_at(200), (0, 0))
        self.assertEqual(await self.rates_at(400), (None, None))
