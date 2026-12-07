"""Read a GS108Tv3's identity and eight Ethernet ports through standard MIBs."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from math import nan

from homeassistant.core import HomeAssistant

from .client import NetgearError, UnsupportedModel
from .const import POLL_SECONDS
from .data import MAX_COUNTER, PORTS, CounterRates, DataError, Snapshot
from .gs_snmp import GsSnmpTransport

SYS_DESCR = "1.3.6.1.2.1.1.1.0"
SYS_OBJECT_ID = "1.3.6.1.2.1.1.2.0"
SYS_UPTIME = "1.3.6.1.2.1.1.3.0"
BRIDGE_ADDRESS = "1.3.6.1.2.1.17.1.1.0"
LLDP_LOCAL_DESCRIPTION = "1.0.8802.1.1.2.1.3.4.0"
NETGEAR = "1.3.6.1.4.1.4526."

IF_ENTRY = "1.3.6.1.2.1.2.2.1"
IF_DESCR, IF_TYPE, IF_SPEED, IF_OPER = (f"{IF_ENTRY}.{col}" for col in (2, 3, 5, 8))
IFX_ENTRY = "1.3.6.1.2.1.31.1.1.1"
IF_NAME, HC_RX, HC_TX, HIGH_SPEED = (f"{IFX_ENTRY}.{col}" for col in (1, 6, 10, 15))
DISCONTINUITY_TIME = f"{IFX_ENTRY}.19"
DOT3_STATS_ENTRY = "1.3.6.1.2.1.10.7.2.1"
FCS_ERRORS = f"{DOT3_STATS_ENTRY}.3"
DUPLEX_STATUS = f"{DOT3_STATS_ENTRY}.19"

ENT_ENTRY = "1.3.6.1.2.1.47.1.1.1.1"
ENT_CLASS, ENT_FIRMWARE, ENT_SOFTWARE, ENT_SERIAL, ENT_MODEL = (
    f"{ENT_ENTRY}.{col}" for col in (5, 9, 10, 11, 13)
)
MODEL_NAME = re.compile(r"(?<![A-Za-z0-9])GS108Tv3(?![A-Za-z0-9])", re.I)
PORT_NAME = re.compile(r"(?:g|GigabitEthernet)\s*([1-8])", re.I)
REVISION = re.compile(r"[vV]?(\d{1,3}(?:\.\d{1,3}){3})")
DESCR_REVISION = re.compile(
    r"\b(?:firmware|software)(?:\s+(?:version|revision))?\s*[:=]?\s*[vV]?"
    r"(\d{1,3}(?:\.\d{1,3}){3})(?![\w.])", re.I
)


def _text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("ascii", errors="replace").strip(" \t\r\n\x00")
    return value.strip() if isinstance(value, str) else ""


def _unsigned(value: object, maximum: int) -> int | None:
    return value if type(value) is int and 0 <= value <= maximum else None


def _bridge_mac(value: object) -> str | None:
    if not isinstance(value, bytes) or len(value) != 6 or value == bytes(6) or value[0] & 1:
        return None
    return value.hex(":")


def _port_number(name: object) -> int | None:
    match = PORT_NAME.fullmatch(_text(name))
    return int(match[1]) if match else None


class Gs108tConnection:
    """Read-only SNMP connection to the configured NETGEAR GS108Tv3."""

    def __init__(self, hass: HomeAssistant, settings: Mapping) -> None:
        self.settings = dict(settings)
        self.transport = GsSnmpTransport(
            hass, settings["host"], settings.get("port", 161), settings["community"]
        )
        self._rates = CounterRates(POLL_SECONDS)
        self._last_uptime_ticks = None

    def detach(self) -> None:
        """The shared SNMP engine and its UDP transport belong to Home Assistant."""

    async def _identity(self, system: dict) -> tuple[str | None, str | None]:
        object_id = _text(system.get(SYS_OBJECT_ID)).lstrip(".")
        if object_id and not object_id.startswith(NETGEAR):
            raise UnsupportedModel("The SNMP agent does not identify a NETGEAR device")

        description = _text(system.get(SYS_DESCR))
        classes = await self.transport.walk(ENT_CLASS)
        # A GS108Tv3 is a standalone switch. Avoid taking serial/firmware from
        # a module, fan, interface, or an arbitrarily chosen chassis.
        chassis = [index for index, value in classes.items() if value == 3]
        fields = {}
        if len(chassis) == 1:
            index = chassis[0]
            columns = (ENT_MODEL, ENT_SOFTWARE, ENT_FIRMWARE, ENT_SERIAL)
            row = await self.transport.get([f"{column}.{index}" for column in columns])
            fields = {column: _text(row.get(f"{column}.{index}")) for column in columns}

        if not (MODEL_NAME.search(description) or MODEL_NAME.search(fields.get(ENT_MODEL, ""))):
            local = await self.transport.get([LLDP_LOCAL_DESCRIPTION])
            if not MODEL_NAME.search(_text(local.get(LLDP_LOCAL_DESCRIPTION))):
                raise UnsupportedModel("The SNMP agent did not identify itself as GS108Tv3")

        firmware = None
        for column in (ENT_SOFTWARE, ENT_FIRMWARE):
            if match := REVISION.fullmatch(fields.get(column, "")):
                firmware = match[1]
                break
        if firmware is None and (match := DESCR_REVISION.search(description)):
            firmware = match[1]
        serial = fields.get(ENT_SERIAL, "")
        if (
            not re.fullmatch(r"[a-zA-Z0-9-]{6,32}", serial)
            or len(set(serial.upper())) == 1
            or serial.lower() == "unknown"
        ):
            serial = None
        return firmware, serial

    async def _port_indices(self) -> dict[int, int]:
        types = await self.transport.walk(IF_TYPE)
        names = await self.transport.walk(IF_NAME)
        ethernet = [index for index, kind in types.items() if kind == 6]
        ports = {index: _port_number(names.get(index)) for index in ethernet}
        missing = [index for index, port in ports.items() if port is None]
        if missing:
            rows = await self.transport.get([f"{IF_DESCR}.{index}" for index in missing])
            for index in missing:
                ports[index] = _port_number(rows.get(f"{IF_DESCR}.{index}"))
        mapped = {}
        for index, port in ports.items():
            if port is None:
                continue
            if port in mapped:
                raise DataError("Ambiguous physical Ethernet port mapping")
            mapped[port] = index
        if not mapped:
            raise DataError("Missing physical Ethernet port mapping")
        return mapped

    async def async_read(self) -> Snapshot:
        try:
            async with asyncio.timeout(25):
                return await self._poll()
        except TimeoutError:
            self._rates.clear()
            raise NetgearError("GS108Tv3 SNMP poll timed out") from None
        except (NetgearError, DataError):
            self._rates.clear()
            raise

    async def _poll(self) -> Snapshot:
        system = await self.transport.get([SYS_DESCR, SYS_OBJECT_ID, SYS_UPTIME, BRIDGE_ADDRESS])
        firmware, serial = await self._identity(system)
        port_indices = await self._port_indices()
        columns = (IF_OPER, HIGH_SPEED, IF_SPEED, HC_RX, HC_TX, DISCONTINUITY_TIME, DUPLEX_STATUS, FCS_ERRORS)
        received_at: dict[str, float] = {}
        rows = await self.transport.get(
            [f"{column}.{index}" for index in port_indices.values() for column in columns],
            received_at=received_at,
        )
        ticks = _unsigned(system.get(SYS_UPTIME), 2**32 - 1)
        if self._last_uptime_ticks is not None and (ticks is None or ticks < self._last_uptime_ticks):
            self._rates.clear()
        self._last_uptime_ticks = ticks
        mac = _bridge_mac(system.get(BRIDGE_ADDRESS))
        values = {
            "device.firmware": firmware,
            "switch.uptime_s": ticks // 100 if ticks is not None else None,
        }
        links = []
        rates = {"rx": [], "tx": []}
        for port in sorted(PORTS):
            index = port_indices.get(port)
            prefix = f"port.{port}."
            oper = rows.get(f"{IF_OPER}.{index}")
            link = {1: True, 2: False, 7: False}.get(oper)
            links.append(link)
            speed = None
            duplex = None
            if link:
                duplex = {2: "half", 3: "full"}.get(rows.get(f"{DUPLEX_STATUS}.{index}"))
                high = rows.get(f"{HIGH_SPEED}.{index}")
                if high in (10, 100, 1000):
                    speed = high
                else:
                    speed = {10_000_000: 10, 100_000_000: 100, 1_000_000_000: 1000}.get(
                        rows.get(f"{IF_SPEED}.{index}")
                    )
            values[prefix + "link"] = link
            values[prefix + "speed_mbit_s"] = speed
            values[prefix + "duplex"] = duplex
            values[prefix + "crc_packets"] = _unsigned(rows.get(f"{FCS_ERRORS}.{index}"), 2**32 - 1)
            discontinuity = _unsigned(rows.get(f"{DISCONTINUITY_TIME}.{index}"), 2**32 - 1)
            identity = (mac, serial, firmware, index, discontinuity, ticks is not None, link)
            # A missing negotiated speed does not invalidate the octet counters.
            # Bound their growth by the physical 1 Gbit/s port capacity in that case.
            speed_limit = 0 if link is False else speed or 1000
            for direction, oid in (("rx", HC_RX), ("tx", HC_TX)):
                instance = f"{oid}.{index}"
                count = _unsigned(rows.get(instance), MAX_COUNTER)
                values[prefix + direction + "_bytes"] = count
                rate = self._rates.sample(
                    port, direction, count, received_at.get(instance, nan), identity, speed_limit
                )
                values[prefix + direction + "_mbit_s"] = rate
                rates[direction].append(rate)
        values["switch.links_up"] = sum(links) if None not in links else None
        for direction, readings in rates.items():
            values[f"switch.{direction}_mbit_s"] = sum(readings) if None not in readings else None
        return Snapshot(values, firmware, mac, serial)
