"""Read numeric SNMPv2c objects from one configured GS108Tv3."""

import asyncio
from contextlib import asynccontextmanager
from ipaddress import IPv6Address
import socket
from time import monotonic

from pyasn1.error import PyAsn1Error
from pyasn1.type import univ
from pysnmp.error import PySnmpError
from pysnmp.hlapi.v3arch.asyncio import (
    CommunityData,
    ContextData,
    ObjectIdentity,
    ObjectType,
    Udp6TransportTarget,
    UdpTransportTarget,
    bulk_cmd,
    get_cmd,
)
from pysnmp.proto.rfc1905 import EndOfMibView

from homeassistant.components.snmp.util import async_get_snmp_engine
from homeassistant.core import HomeAssistant

from .client import NetgearError


type Value = int | str | bytes
_BATCH = 12
_MAX_ROWS = 256


def _value(value) -> Value | None:
    if isinstance(value, univ.Null):
        return None  # noSuchObject, noSuchInstance and endOfMibView
    if isinstance(value, univ.Integer):
        return int(value)
    if isinstance(value, univ.ObjectIdentifier):
        return ".".join(map(str, value))
    if isinstance(value, univ.OctetString):
        return value.asOctets()
    raise NetgearError("Unexpected SNMP data type")


def _bindings(response):
    error, status, _, bindings = response
    if error or status:
        # Library errors can include the target or credentials.
        raise NetgearError("The switch did not complete the SNMP request")
    return bindings


class GsSnmpTransport:
    """Use Home Assistant's shared SNMP engine and its shutdown handler."""

    def __init__(self, hass: HomeAssistant, host: str, port: int, community: str) -> None:
        if not host or not community or not 1 <= port <= 65535:
            raise ValueError("An SNMP host, port and community are required")
        self._hass = hass
        self._host = host
        self._port = port
        self._auth = CommunityData(community, mpModel=1)

    async def _command_args(self):
        # Resolve once per operation, allowing hostnames with only an AAAA record
        # and allowing a configured hostname to move between polling cycles.
        addresses = await asyncio.get_running_loop().getaddrinfo(
            self._host, self._port, type=socket.SOCK_DGRAM, proto=socket.IPPROTO_UDP
        )
        for family, _, _, _, address in addresses:
            if family == socket.AF_INET:
                break
            # PySNMP 7.1's UDP6 carrier discards the scope ID at send time.
            if family == socket.AF_INET6 and not address[3] and not IPv6Address(address[0]).is_link_local:
                break
        else:
            raise NetgearError("Use IPv4 or an IPv6 address that does not require an interface scope")
        target_type = Udp6TransportTarget if family == socket.AF_INET6 else UdpTransportTarget
        target = await target_type.create((address[0], self._port), timeout=2, retries=1)
        engine = await async_get_snmp_engine(self._hass)
        return engine, self._auth, target, ContextData()

    @asynccontextmanager
    async def _request(self):
        try:
            async with asyncio.timeout(15):
                yield await self._command_args()
        except (PySnmpError, PyAsn1Error, OSError, ValueError, IndexError):
            raise NetgearError("Could not read the switch through SNMP") from None

    async def get(
        self, oids: list[str], *, received_at: dict[str, float] | None = None
    ) -> dict[str, Value]:
        """Read supported objects and optionally record their response packet's arrival time."""
        result = {}
        if not oids:
            return result
        async with self._request() as args:
            for start in range(0, len(oids), _BATCH):
                group = oids[start:start + _BATCH]
                variables = [ObjectType(ObjectIdentity(oid)) for oid in group]
                bindings = _bindings(await get_cmd(*args, *variables, lookupMib=False))
                packet_time = monotonic()
                if len(bindings) != len(group):
                    raise NetgearError("Incomplete SNMP response")
                for expected, (name, value) in zip(group, bindings, strict=True):
                    if ".".join(map(str, name)) != expected:
                        raise NetgearError("Unexpected SNMP response object")
                    if (decoded := _value(value)) is not None:
                        result[expected] = decoded
                        if received_at is not None:
                            received_at[expected] = packet_time
        return result

    async def walk(self, root: str) -> dict[int, Value]:
        """Read one bounded, singly indexed column using paginated GETBULK."""
        prefix = tuple(map(int, root.split(".")))
        cursor = prefix
        result = {}
        rows = 0
        async with self._request() as args:
            while True:
                variable = ObjectType(ObjectIdentity(cursor))
                bindings = _bindings(await bulk_cmd(*args, 0, _BATCH, variable, lookupMib=False))
                if not bindings:
                    return result
                for name, value in bindings:
                    current = tuple(name)
                    if isinstance(value, EndOfMibView) or current[:len(prefix)] != prefix:
                        return result
                    if current == prefix and isinstance(value, univ.Null):
                        return result
                    if current <= cursor or len(current) != len(prefix) + 1:
                        raise NetgearError("Invalid SNMP table cursor")
                    rows += 1
                    if rows > _MAX_ROWS:
                        raise NetgearError("SNMP table exceeded the expected size")
                    cursor = current
                    if (decoded := _value(value)) is not None:
                        result[current[-1]] = decoded
