# NETGEAR MS108EUP; GS108Tv3

A Home Assistant integration for two NETGEAR eight-port switches. It creates a Home Assistant device for each switch and reads its telemetry every 30 seconds.

## Requirements

| Switch | Prepare before setup | Additional Home Assistant integrations |
|---|---|---|
| **NETGEAR MS108EUP** | English management interface on firmware **1.0.2.9**, reachable from Home Assistant. Have the switch's local management password ready. | None |
| **NETGEAR GS108Tv3** | Enable **SNMPv2c** on the switch. Set a read-only community and allow the Home Assistant host to query it on UDP port `161` or your configured port. | None. The integration uses Home Assistant's built-in SNMP support automatically. |

HACS is optional. [HA Home Card](https://github.com/4hot/ha-home-card) is an optional dashboard card for both switches.

## Install with HACS

1. In HACS, open **⋮ → Custom repositories**.
2. Enter `https://github.com/4hot/ha-netgear-ms108eup` and choose **Integration**.
3. Download **NETGEAR MS108EUP; GS108Tv3**, then restart Home Assistant.

[Open the NETGEAR integration in HACS](https://my.home-assistant.io/redirect/hacs_repository/?owner=4hot&repository=ha-netgear-ms108eup&category=integration)

## Install manually

1. Download [integration.zip](https://github.com/4hot/ha-netgear-ms108eup/releases/latest/download/integration.zip).
2. Extract the ZIP into the Home Assistant configuration directory. The final path is `/config/custom_components/netgear_ms108eup/manifest.json`.
3. Restart Home Assistant.

## Add a switch

1. Open **Settings → Devices & services → Add integration → NETGEAR MS108EUP; GS108Tv3** and select the model.
2. For **MS108EUP**, enter the management address and switch password. A bare host uses HTTPS. Enter the full HTTP address, such as `http://switch.example.invalid`, for a switch configured for HTTP. HTTPS certificate verification is enabled by default.
3. For **GS108Tv3**, enter the host or IP address, the UDP port and the SNMPv2c read community.
4. Open the device in Home Assistant. Check link states against the switch. RX and TX rates appear after two successful polls.

Use **Reconfigure** on the integration entry to update the address or SNMP community. If the MS108EUP reaches its login limit, close an existing web session or wait for it to expire.

## Entities and controls

| Model | Switch-wide data | Per-port data and controls |
|---|---|---|
| **MS108EUP** | Firmware, uptime, active ports, RX/TX totals, PoE usage and budget, power LED and port LEDs | Link, speed, duplex, RX/TX rates, counters, CRC errors, PoE status and measurements. Two controls manage the power LED and all port LEDs together. |
| **GS108Tv3** | Firmware when reported, SNMP uptime, active ports, combined RX/TX rates | Read-only link, negotiated speed, duplex, RX/TX rates and byte counters, plus CRC/FCS errors when reported. |

Traffic rates use the difference between successive counter readings. Totals appear when all eight values for that direction are available. After a counter reset or switch restart, let the integration collect a fresh pair of readings.

Protocol references include the [NETGEAR MS108EUP manual](https://www.downloads.netgear.com/files/GDC/MS108EUP/MS108EUP_UM_EN.pdf), the [GS108Tv3 manual](https://www.downloads.netgear.com/files/GDC/GS108Tv3/GS108Tv3_GS110TPv3_GS110TPP_UM_EN.pdf) and [ha-netgear-plus](https://github.com/foxey/ha-netgear-plus).
