"""Local MS108EUP 1.0.2.9 telemetry, based on the Homelab Dashboard port profile."""

import math
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from html.parser import HTMLParser
from time import monotonic

FIRMWARE = "1.0.2.9"
PORTS = frozenset(range(1, 9))
MAX_COUNTER = 2**64 - 1
HEADERS = ("Port", "Bytes Received", "Bytes Sent", "CRC Error Packets")
Value = int | float | str | bool | None


class DataError(ValueError):
    """The device did not return the expected page structure."""


class FirmwareError(DataError):
    """The active firmware does not match the reviewed page profile."""


@dataclass(frozen=True)
class Snapshot:
    values: dict[str, Value]
    firmware: str | None
    mac: str | None
    serial: str | None


@dataclass(repr=False, eq=False)
class Node:
    tag: str
    attrs: dict
    parent: object = None
    children: list = field(default_factory=list)
    parts: list = field(default_factory=list)

    def text(self):
        return " ".join("".join(p.text() if isinstance(p, Node) else p for p in self.parts).split())

    def walk(self):
        yield self
        for child in self.children:
            yield from child.walk()

    def select(self, css, tag=None):
        return [
            n
            for n in self.walk()
            if css in n.attrs.get("class", "").split() and (tag is None or n.tag == tag)
        ]


class Document(HTMLParser):
    """Bounded semantic DOM; inert content and attribute values are never evaluated."""

    TAGS = {"div", "span", "p", "table", "thead", "tbody", "tfoot", "tr", "td", "th"}
    INERT = {"script", "style", "template", "textarea", "title", "noscript"}

    def __init__(self, body, *, poe_footer=False):
        super().__init__(convert_charrefs=True)
        if not isinstance(body, bytes) or not 1 <= len(body) <= 512 * 1024:
            raise DataError("Invalid page size")
        self.nodes = 0
        self.checkboxes = {}
        self.root = Node("root", {})
        self.stack, self.inert = [self.root], []
        self.poe_footer, self.footer_closed = poe_footer, False
        try:
            self.feed(body.decode("utf-8", errors="strict"))
            self.close()
            if len(self.stack) != 1 or self.inert:
                raise ValueError
        except (ValueError, UnicodeError, RecursionError, AssertionError):
            raise DataError("Unrecognized page structure") from None

    def handle_starttag(self, tag, attrs):
        self.nodes += 1
        if self.nodes > 8192 or len(attrs) > 32 or len(dict(attrs)) != len(attrs):
            raise ValueError
        if len(self.stack) + len(self.inert) >= 128:
            raise ValueError
        if tag in self.INERT:
            self.inert.append(tag)
        if self.inert:
            return
        attrs_dict = dict(attrs)
        if tag == "input" and attrs_dict.get("type") == "checkbox":
            name = attrs_dict.get("name")
            if name in {"portLedStatus", "pwrLedStatus", "dhcpMode", "uninterruptedPoeStatus"}:
                self.checkboxes[name] = (
                    None if name in self.checkboxes else "checked" in attrs_dict
                )
        uptime_label = tag == "label" and "timesec" in self.stack[-1].attrs.get("class", "").split()
        if tag not in self.TAGS and not uptime_label:
            return
        if tag in {"div", "p"} and self.stack[-1].tag == "p":
            self.stack.pop()
        if tag in {"td", "th", "tr"} and self.stack[-1].tag in {"td", "th"}:
            self.stack.pop()
        if tag == "tr" and self.stack[-1].tag == "tr":
            self.stack.pop()
        a = {k: v or "" for k, v in attrs if k in {"id", "class"}}
        node = Node(tag, a, self.stack[-1])
        self.stack[-1].children.append(node)
        self.stack[-1].parts.append(node)
        self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        if tag in self.TAGS or tag in self.INERT:
            raise ValueError
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if self.inert:
            if tag == self.inert[-1]:
                self.inert.pop()
            return
        if tag not in self.TAGS and not (tag == self.stack[-1].tag == "label"):
            return
        if (
            tag == "div"
            and len(self.stack) == 1
            and self.poe_footer
            and not self.footer_closed
            and any(n.attrs.get("id") == "devicesContainer" for n in self.root.walk())
        ):
            # The reviewed PoE config fragment has one stray footer </div> after
            # the closed devicesContainer. No repair within any port/container.
            self.footer_closed = True
            return
        if tag in {"td", "th"}:
            # Reviewed 1.0.2.9 PoE UI cells omit decorative span ends. HTML cell
            # scope closes inline spans; never repair port divs or table rows.
            while self.stack[-1].tag in {"span", "p"}:
                self.stack.pop()
        if tag == "div" and self.stack[-1].tag == "p":
            self.stack.pop()
        if tag in {"tr", "table", "tbody", "thead", "tfoot"}:
            if self.stack[-1].tag in {"td", "th"}:
                self.stack.pop()
            if tag != "tr" and self.stack[-1].tag == "tr":
                self.stack.pop()
        if len(self.stack) == 1 or self.stack[-1].tag != tag:
            raise ValueError
        self.stack.pop()

    def handle_data(self, text):
        if not self.inert:
            self.stack[-1].parts.append(text)


def one(nodes):
    if len(nodes) != 1:
        raise DataError("Unrecognized page structure")
    return nodes[0]


def port_number(text):
    # Firmware labels are '<physical number> - <editable name>'. Only the fixed
    # prefix is used. The suffix never becomes a key, diagnostic, metric or name.
    match = re.fullmatch(r"([1-8])(?:\s+-\s?.{0,100})?", text)
    if not match or any(ord(c) < 32 for c in text):
        raise DataError("Unrecognized page structure")
    return int(match[1])


def port_groups(root):
    groups = {}
    for wrap in root.select("port-wrap", "div"):
        labels = wrap.select("port-number", "span")
        if not labels:  # A UI header in poePortConf, not a physical-port row.
            continue
        number = port_number(one(labels).text())
        if number in groups:
            raise DataError("Unrecognized page structure")
        groups[number] = wrap
    if groups.keys() != PORTS:
        raise DataError("Unrecognized page structure")
    return groups


def next_value(root, label, label_tag="p", value_tag="p"):
    matches = [node for node in root.walk() if node.tag == label_tag and node.text().rstrip(":") == label]
    if len(matches) != 1:
        return None
    node = matches[0]
    siblings = node.parent.children
    following = siblings[siblings.index(node) + 1:siblings.index(node) + 2]
    return following[0].text() if following and following[0].tag == value_tag else None


def text_field(root, css, tag=None):
    nodes = root.select(css, tag)
    return nodes[0].text() if len(nodes) == 1 else None


def select_value(text, choices):
    return text if text in choices else None


def normalized_choice(text, choices):
    return text.lower() if text in choices else None


def power_limit(text):
    if text is not None and re.fullmatch(r"[0-9]{1,2}(?:\.[0-9]{1,3})?", text):
        value = float(text)
        if value <= 60:
            return value
    return None


SPEEDS = {"10M": 10, "100M": 100, "1000M": 1000, "2500M": 2500, "1G": 1000, "2.5G": 2500}
SPEED_LINK = re.compile(r"(10M|100M|1000M|2500M|1G|2\.5G)(?: (Full|Half))?")
PORT_LIMITS = {"No Limit", "512 Kbit/s", *(f"{2**n} Mbit/s" for n in range(10))}
POE_MODES = {
    "802.3af", "Legacy", "Pre-802.3at", "802.3at", "Pre-802.3bt",
    "Pre-802.3bt(max power)", "802.3bt-Type3", "802.3bt-type3",
}


def dashboard(doc):
    root = doc.root
    result = {}
    for number, wrap in port_groups(root).items():
        status = one(wrap.select("status-on-port", "span"))
        section = one(wrap.select("port-status", "div"))
        active = "port-connected" in status.attrs.get("class", "").split()
        link = {("CONNECTED", True): True, ("AVAILABLE", False): False}.get((status.text(), active))
        speed = SPEED_LINK.fullmatch(text_field(section, "link-speed-text", "p") or "") if link else None
        configured = text_field(section, "speed-text", "p")
        result[number] = {
            "link": link,
            "speed_mbit_s": SPEEDS[speed[1]] if speed else None,
            "duplex": speed[2].lower() if speed and speed[2] else None,
            "configured_speed": configured if configured in {"Auto", "Disable"} or SPEED_LINK.fullmatch(configured or "") else None,
            "ingress_limit": select_value(text_field(section, "ingress-text", "p"), PORT_LIMITS),
            "egress_limit": select_value(text_field(section, "egress-text", "p"), PORT_LIMITS),
            "flow_control": {"ON": True, "OFF": False}.get(text_field(section, "flow-text", "p")),
        }
    return result


LED_FIELDS = {"switch.port_leds": "portLedStatus", "switch.power_led": "pwrLedStatus"}


def metadata(doc):
    root = doc.root
    model = next_value(root, "Model Number")
    if model is not None and model != "MS108EUP":
        raise DataError("Unexpected device model")
    firmware = next_value(root, "Firmware Version")
    if firmware is None:
        raise DataError("Missing firmware")
    if firmware != FIRMWARE:
        raise FirmwareError("Unsupported firmware")
    mac = next_value(root, "MAC Address") or ""
    if re.fullmatch(r"[0-9a-f]{2}([:-])[0-9a-f]{2}(?:\1[0-9a-f]{2}){4}", mac, re.I):
        mac = mac.replace("-", ":").lower()
        if mac == "00:00:00:00:00:00" or int(mac[:2], 16) & 1:
            mac = None
    else:
        mac = None
    serial = next_value(root, "Serial Number") or ""
    if not re.fullmatch(r"[A-Za-z0-9]{6,32}", serial) or len(set(serial.upper())) == 1 or serial.lower() == "unknown":
        serial = None
    uptime = next_value(root, "System Uptime", "label", "span") or ""
    match = re.fullmatch(r"(\d{1,8}) hrs?, (\d{1,2}) mins?, (\d{1,2}) secs?", uptime)
    seconds = None
    if match:
        hours, minutes, seconds_part = map(int, match.groups())
        if minutes < 60 and seconds_part < 60:
            seconds = hours * 3600 + minutes * 60 + seconds_part
    return firmware, mac, serial, seconds


def uint(text):
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,19})", text):
        return None
    value = int(text)
    return value if value <= MAX_COUNTER else None


def counters(doc):
    root = doc.root
    candidates = []
    for table in [n for n in root.walk() if n.tag == "table"]:
        rows = [n for n in table.children if n.tag == "tr"]
        for section in [n for n in table.children if n.tag in {"tbody", "thead", "tfoot"}]:
            rows.extend(n for n in section.children if n.tag == "tr")
        if not rows:
            continue
        headers = [c.text() for c in rows[0].children if c.tag in {"td", "th"}]
        if len(headers) == 4 and set(headers) == set(HEADERS):
            candidates.append((rows, headers))
    rows, headers = one(candidates)
    positions = {key: headers.index(key) for key in HEADERS}
    result = {}
    if len(rows) != 9:
        raise DataError("Invalid counter table")
    for row in rows[1:]:
        cells = [n for n in row.children if n.tag in {"td", "th"}]
        if len(cells) != 4 or any(n.tag == "table" for n in row.walk()):
            raise DataError("Invalid counter table")
        number = port_number(cells[positions["Port"]].text())
        if number in result:
            raise DataError("Invalid counter table")
        result[number] = {
            key: uint(cells[positions[header]].text())
            for key, header in zip(
                ("rx_bytes", "tx_bytes", "crc_packets"), HEADERS[1:], strict=True
            )
        }
    if result.keys() != PORTS:
        raise DataError("Invalid counter table")
    return result


def poe_config(doc):
    container = one([n for n in doc.root.walk() if n.attrs.get("id") == "devicesContainer"])
    result = {}
    for number, wrap in port_groups(container).items():
        result[number] = {
            "poe_admin": {"Enable": True, "Disable": False}.get(text_field(wrap, "admin-state", "span")),
            "poe_mode": select_value(text_field(wrap, "Power-Mode-text", "span"), POE_MODES),
            "poe_priority": normalized_choice(text_field(wrap, "port-priority", "p"), {"Critical", "High", "Low"}),
            "poe_limit_type": normalized_choice(text_field(wrap, "Power-Limit-Type-text", "p"), {"User", "Class", "None"}),
            "poe_limit_w": power_limit(text_field(wrap, "Power-Limit-text", "p")),
            "poe_detection": select_value(text_field(wrap, "Detection-Type-text", "p"), {"IEEE802", "Legacy", "4pt 802.3af + Legacy"}),
            "poe_long_detection": {"Enable": True, "Disable": False}.get(text_field(wrap, "Longer-Detection-text", "p")),
        }
    return result


POE_FIELDS = {
    "poe_power_w": ("OutputPower-text", {"Output Power (W)"}, 0, 1000, 1),
    "poe_voltage_v": ("OutputVoltage-text", {"Output Voltage (V)"}, 0, 100, 1),
    "poe_current_a": ("OutputCurrent-text", {"Output Current (mA)"}, 0, 5000, 0.001),
    # Some 1.0.2.9 pages display the UTF-8 bytes of U+2103 as Latin-1.
    "poe_temperature_c": ("Temperature-text", {"Temperature (°C)", "Temperature (℃)", "Temperature (\u00e2\u0084\u0083)"}, -40, 150, 1),
}
POE_FAULTS = {
    "No Error": "none", "MPS Absent": "mps_absent", "Short": "short",
    "Overload": "overload", "Power Denied": "power_denied", "Startup Failure": "startup_failure",
    "Over Voltage": "over_voltage", "Under Voltage": "under_voltage", "Thermal Shutdown": "thermal_shutdown",
}


def poe_status(doc):
    result = {}
    for number, wrap in port_groups(doc.root).items():
        values = {}
        for key, (css, labels, low, high, scale) in POE_FIELDS.items():
            value = None
            nodes = wrap.select(css, "p")
            if len(nodes) == 1:
                node = nodes[0]
                siblings = node.parent.children
                index = siblings.index(node)
                label = siblings[index - 1] if index else None
                if label and label.tag == "p" and label.text() in labels:
                    text = node.text()
                    if re.fullmatch(r"-?(?:0|[1-9][0-9]{0,4})(?:\.[0-9]{1,6})?", text):
                        raw = float(text)
                        if low <= raw <= high:
                            value = raw * scale
            values[key] = value
        values["poe_delivery"] = {"Delivering Power": "delivering", "Searching": "searching"}.get(text_field(wrap, "Status-text", "span"))
        values["poe_fault"] = POE_FAULTS.get(text_field(wrap, "Fault-Status-text", "p"))
        pd_class = re.fullmatch(r"Class@([0-8])@", text_field(wrap, "Class-text", "span") or "")
        values["poe_class"] = int(pd_class[1]) if pd_class else None
        result[number] = values
    return result


PORT_FIELDS = {
    "dashboard": ("link", "speed_mbit_s", "duplex", "configured_speed", "ingress_limit", "egress_limit", "flow_control"),
    "counters": ("rx_bytes", "tx_bytes", "crc_packets"),
    "poe_config": ("poe_admin", "poe_mode", "poe_priority", "poe_limit_type", "poe_limit_w", "poe_detection", "poe_long_detection"),
    "poe_status": ("poe_delivery", "poe_fault", "poe_class", *POE_FIELDS),
}
RATE_INPUTS = {"rx_mbit_s": "rx_bytes", "tx_mbit_s": "tx_bytes", "crc_delta": "crc_packets"}


@dataclass
class Baseline:
    count: int
    tick: float
    generation: tuple


class CounterRates:
    """Track adjacent samples independently for each port and counter."""

    def __init__(self, interval: float):
        self.max_elapsed = max(90, 3 * interval)
        self.baselines = {}

    def clear(self):
        self.baselines.clear()

    def sample(self, port, field, count, tick, generation, speed_limit):
        key = (port, field)
        previous = self.baselines.pop(key, None)
        if type(count) is not int or not math.isfinite(tick):
            return None
        self.baselines[key] = Baseline(count, tick, generation)
        if previous is None or previous.generation != generation:
            return None
        elapsed = tick - previous.tick
        if not 0 < elapsed <= self.max_elapsed or count < previous.count:
            return None
        delta = count - previous.count
        if field == "crc_packets":
            return delta
        rate = 8 * delta / elapsed / 1_000_000
        return rate if rate <= speed_limit else None


class Telemetry:
    """Parse one snapshot at a time; per-port rate baselines live only in RAM."""

    def __init__(self, interval: float = 60):
        self.rates = CounterRates(interval)
        self.last_uptime = None

    def parse(
        self, pages: Mapping[str, bytes], *, tick: float | None = None,
        generation: int = 0, unsupported: Collection[str] = (),
    ) -> Snapshot:
        tick = monotonic() if tick is None else tick
        try:
            doc = Document(pages.get("dashboard"))
            version, mac, serial, uptime = metadata(doc)
            data = {"dashboard": dashboard(doc)}
        except DataError:
            self.rates.clear()
            self.last_uptime = None
            raise
        if uptime is not None and self.last_uptime is not None and uptime < self.last_uptime:
            self.rates.clear()
        self.last_uptime = uptime
        values = {
            "device.firmware": version, "switch.uptime_s": uptime,
            "switch.dhcp": doc.checkboxes.get("dhcpMode"),
            **{key: doc.checkboxes.get(field) for key, field in LED_FIELDS.items()},
            "switch.uninterrupted_poe": None, "read.dashboard": "accepted",
        }
        for alias, parser in (("counters", counters), ("poe_config", poe_config), ("poe_status", poe_status)):
            data[alias] = {}
            if alias not in pages:
                values[f"read.{alias}"] = "unsupported" if alias in unsupported else "unavailable"
                continue
            try:
                doc = Document(pages[alias], poe_footer=alias == "poe_config")
                data[alias] = parser(doc)
                if alias == "poe_config":
                    values["switch.uninterrupted_poe"] = doc.checkboxes.get("uninterruptedPoeStatus")
                values[f"read.{alias}"] = "accepted"
            except DataError:
                values[f"read.{alias}"] = "invalid"
        for port in sorted(PORTS):
            prefix = f"port.{port}."
            for alias, fields in PORT_FIELDS.items():
                readings = data[alias].get(port, {})
                for field in fields:
                    values[prefix + field] = readings.get(field)
            link = values[prefix + "link"]
            speed = values[prefix + "speed_mbit_s"]
            identity = (generation, version, mac, serial, link, speed)
            for key, field in RATE_INPUTS.items():
                values[prefix + key] = self.rates.sample(
                    port, field, values[prefix + field], tick, identity, speed or 0
                )
        for key, field in (("links_up", "link"), ("rx_mbit_s", "rx_mbit_s"), ("tx_mbit_s", "tx_mbit_s"), ("poe_power_w", "poe_power_w")):
            readings = [values[f"port.{port}.{field}"] for port in PORTS]
            values[f"switch.{key}"] = sum(readings) if None not in readings else None
        return Snapshot(values, version, mac, serial)
