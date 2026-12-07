"""Verify the GS108Tv3 SNMP transport using PySNMP's response value types."""

import asyncio
import socket
import unittest
from unittest.mock import AsyncMock, patch

from pyasn1.codec.ber import decoder, encoder
from pyasn1.type import univ
import pytest
from pysnmp.entity.engine import SnmpEngine
from pysnmp.error import PySnmpError
from pysnmp.proto.api import v2c
from pysnmp.proto.rfc1902 import Counter64, TimeTicks
from pysnmp.proto.rfc1905 import endOfMibView, noSuchInstance

from custom_components.netgear_ms108eup import gs_snmp
from custom_components.netgear_ms108eup.client import NetgearError


ROOT = "1.3.6.1.2.1.2.2.1.3"


def response(pairs):
    return None, 0, 0, [(univ.ObjectIdentifier(oid), value) for oid, value in pairs]


class GsTransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.transport = gs_snmp.GsSnmpTransport(None, "switch.example", 161, "test-community")

    def mock_target(self):
        mock = patch.object(self.transport, "_command_args", new_callable=AsyncMock, return_value=())
        self.addCleanup(mock.stop)
        mock.start()

    async def test_get_converts_values_batches_and_skips_missing(self):
        self.mock_target()
        oids = [f"{ROOT}.{index}" for index in range(1, 15)]
        values = [TimeTicks(500), univ.OctetString(b"\x00\xff"), univ.ObjectIdentifier(ROOT),
                  noSuchInstance, Counter64(2**62)] + [univ.Integer(0)] * 9
        pairs = list(zip(oids, values, strict=True))
        with patch.object(gs_snmp, "get_cmd", side_effect=[response(pairs[:12]), response(pairs[12:])]) as get:
            result = await self.transport.get(oids)
        self.assertEqual(get.await_count, 2)
        self.assertEqual(len(result), 13)
        self.assertEqual([result[oid] for oid in oids[:3]], [500, b"\x00\xff", ROOT])
        self.assertNotIn(oids[3], result)
        self.assertEqual(result[oids[4]], 2**62)
        self.assertEqual(result[oids[-1]], 0)

    async def test_walk_spans_pages_and_excludes_next_column(self):
        self.mock_target()
        rows = [(f"{ROOT}.{idx}", univ.Integer(6)) for idx in range(1, 18)]
        next_column = ("1.3.6.1.2.1.2.2.1.4.1", univ.Integer(1500))
        with patch.object(
            gs_snmp, "bulk_cmd",
            side_effect=[response(rows[:7]), response(rows[7:] + [next_column])],
        ) as bulk:
            result = await self.transport.walk(ROOT)
        self.assertEqual(result, dict.fromkeys(range(1, 18), 6))
        self.assertEqual(bulk.await_count, 2)

    async def test_get_timestamps_each_packet_once_and_omits_missing_objects(self):
        self.mock_target()
        oids = [f"{ROOT}.{index}" for index in range(1, 16)]
        pairs = [(oid, Counter64(i)) for i, oid in enumerate(oids)]
        pairs[1] = (oids[1], noSuchInstance)
        received_at = {}
        with (
            patch.object(gs_snmp, "get_cmd", side_effect=[response(pairs[:12]), response(pairs[12:])]) as get,
            patch.object(gs_snmp, "monotonic", side_effect=[100.5, 107.75]) as clock,
        ):
            result = await self.transport.get(oids, received_at=received_at)
        self.assertEqual(get.await_count, 2)
        self.assertEqual(clock.call_count, 2)
        self.assertEqual(received_at.keys(), result.keys())
        self.assertNotIn(oids[1], received_at)
        self.assertEqual(received_at[oids[0]], 100.5)
        self.assertEqual(received_at[oids[11]], 100.5)
        self.assertEqual(received_at[oids[-1]], 107.75)

    async def test_walk_stops_at_end_and_rejects_repeated_cursor_or_oversized_table(self):
        self.mock_target()
        with patch.object(gs_snmp, "bulk_cmd", return_value=response([(ROOT, endOfMibView)])):
            self.assertEqual(await self.transport.walk(ROOT), {})
        row = (ROOT + ".1", univ.Integer(6))
        with patch.object(gs_snmp, "bulk_cmd", return_value=response([row, row])):
            with self.assertRaisesRegex(NetgearError, "cursor"):
                await self.transport.walk(ROOT)
        with patch.object(gs_snmp, "_MAX_ROWS", 1), patch.object(
            gs_snmp, "bulk_cmd", return_value=response([row, (ROOT + ".2", univ.Integer(6))])
        ):
            with self.assertRaisesRegex(NetgearError, "size"):
                await self.transport.walk(ROOT)

    async def test_get_rejects_mismatched_response_and_omits_error_details(self):
        self.mock_target()
        with patch.object(gs_snmp, "get_cmd", return_value=response([(ROOT + ".2", univ.Integer(5))])):
            with self.assertRaisesRegex(NetgearError, "response object"):
                await self.transport.get([ROOT + ".1"])
        for reply in ((RuntimeError("test-community"), 0, 0, ()), (None, 16, 0, ())):
            with patch.object(gs_snmp, "get_cmd", return_value=reply):
                with self.assertRaises(NetgearError) as caught:
                    await self.transport.get([ROOT])
            self.assertNotIn("test-community", str(caught.exception))
        with patch.object(gs_snmp, "get_cmd", side_effect=PySnmpError("test-community")):
            with self.assertRaises(NetgearError) as caught:
                await self.transport.get([ROOT])
        self.assertNotIn("test-community", str(caught.exception))

    async def test_addresses_use_configured_target_and_shared_engine(self):
        loop = asyncio.get_running_loop()
        for family, address, cls in (
            (socket.AF_INET, ("192.0.2.3", 161), gs_snmp.UdpTransportTarget),
            (socket.AF_INET6, ("2001:db8::3", 161, 0, 0), gs_snmp.Udp6TransportTarget),
        ):
            with (
                self.subTest(family=family),
                patch.object(loop, "getaddrinfo", return_value=[(family, 2, 17, "", address)]) as resolve,
                patch.object(cls, "create", return_value="target") as create,
                patch.object(gs_snmp, "async_get_snmp_engine", return_value="shared") as engine,
            ):
                args = await self.transport._command_args()
                self.assertEqual(args[0], "shared")
                self.assertEqual(args[2], "target")
                self.assertEqual(args[1].message_processing_model, 1)
                self.assertEqual(resolve.await_args.args, ("switch.example", 161))
                create.assert_awaited_once_with((address[0], 161), timeout=2, retries=1)
                engine.assert_awaited_once_with(None)

    async def test_scoped_ipv6_uses_another_resolved_address_or_fails_before_sending(self):
        loop = asyncio.get_running_loop()
        scoped = (socket.AF_INET6, 2, 17, "", ("fe80::2", 161, 0, 7))
        fallback = (socket.AF_INET, 2, 17, "", ("192.0.2.3", 161))
        with (
            patch.object(loop, "getaddrinfo", side_effect=[[scoped, fallback], [scoped]]),
            patch.object(gs_snmp.UdpTransportTarget, "create", return_value="ipv4") as ipv4,
            patch.object(gs_snmp.Udp6TransportTarget, "create") as ipv6,
            patch.object(gs_snmp, "async_get_snmp_engine", return_value="engine"),
        ):
            self.assertEqual((await self.transport._command_args())[2], "ipv4")
            with self.assertRaisesRegex(NetgearError, "interface scope"):
                await self.transport.get([ROOT + ".1"])
            ipv4.assert_awaited_once_with(("192.0.2.3", 161), timeout=2, retries=1)
            ipv6.assert_not_awaited()


@pytest.mark.usefixtures("socket_enabled")
class GsSnmpWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_v2c_get_and_getbulk_with_loopback_agent(self):
        requests = []

        class FakeSwitch(asyncio.DatagramProtocol):
            def connection_made(self, udp):
                self.udp = udp

            def datagram_received(self, packet, peer):
                message, _ = decoder.decode(packet, asn1Spec=v2c.Message())
                pdu = v2c.apiMessage.get_pdu(message)
                requests.append((type(pdu), v2c.apiMessage.get_community(message).asOctets()))
                reply = v2c.apiMessage.get_response(message)
                reply_pdu = v2c.apiMessage.get_pdu(reply)
                if isinstance(pdu, v2c.GetRequestPDU):
                    bindings = [(ROOT + ".3", Counter64(2**50)), (ROOT + ".4", noSuchInstance)]
                else:
                    bindings = [(ROOT + ".3", univ.Integer(6)), (ROOT + ".3", endOfMibView)]
                v2c.apiPDU.set_varbinds(reply_pdu, bindings)
                self.udp.sendto(encoder.encode(reply), peer)

        endpoint, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            FakeSwitch, local_addr=("127.0.0.1", 0), family=socket.AF_INET
        )
        self.addCleanup(endpoint.close)
        agent = gs_snmp.GsSnmpTransport(None, "127.0.0.1", endpoint.get_extra_info("sockname")[1], "local-test")
        engine = SnmpEngine()
        self.addCleanup(engine.close_dispatcher)
        with patch.object(gs_snmp, "async_get_snmp_engine", return_value=engine):
            self.assertEqual(await agent.get([ROOT + ".3", ROOT + ".4"]), {ROOT + ".3": 2**50})
            self.assertEqual(await agent.walk(ROOT), {3: 6})
        self.assertEqual(requests, [(v2c.GetRequestPDU, b"local-test"), (v2c.GetBulkRequestPDU, b"local-test")])
