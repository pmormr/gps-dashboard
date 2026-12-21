"""Pure mapping from ``meshtastic`` library dicts to mesh-tier rows.

The library hands the listener two shapes, both plain dicts built from the
node's protobufs: a **node-DB entry** (``meshtastic.node.updated`` — served for
every known node on connect, then again whenever the node's own DB changes) and
a **received packet** (``meshtastic.receive``). This module turns each into the
typed records ``mesh.store`` writes; nothing here touches the network or the
database, so the whole mapping is testable against captured shapes.

Two protobuf traps shape the code: zero-valued fields are omitted from the dict
(an absent ``role`` means ``CLIENT``, an absent ``hopLimit`` means 0), and every
clock in these dicts is the *sender's* or the *node's*, so a time is used only
when it is plausible and the Pi's own clock stands in otherwise.

A packet is dated by the node's ``rxTime``, not by when the Pi read it: the node
queues what it hears while no API client is connected and replays the backlog
on connect, so arrival time can be an hour or more after the packet was heard.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from common.timefmt import format_canonical

#: Destination node number of a broadcast packet.
BROADCAST_NUM = 0xFFFFFFFF

#: Role a node has when its ``user`` dict carries none (the protobuf default).
DEFAULT_ROLE = 'CLIENT'

SOURCE_BROADCAST = 'broadcast'

# A node without a GPS/RTC lock reports epoch-zero-ish times, and a wrong clock
# can report the future; outside this window the Pi's clock is used instead.
MIN_PLAUSIBLE_EPOCH = 1_577_836_800
MAX_FUTURE_SECONDS = 300


@dataclass(frozen=True)
class PositionFix:
    """A node's position at a moment in time."""

    lat: float
    lon: float
    altitude: float | None
    timestamp: str


@dataclass(frozen=True)
class NodeUpdate:
    """A partial update to one ``mesh_nodes`` row.

    Every field but ``node_num`` is optional, and ``None`` means "this source
    said nothing about it" — the store keeps the row's existing value.
    """

    node_num: int
    heard_utc: str | None = None
    node_id: str | None = None
    long_name: str | None = None
    short_name: str | None = None
    hw_model: str | None = None
    role: str | None = None
    public_key: str | None = None
    hops_away: int | None = None
    snr: float | None = None
    battery_level: int | None = None
    voltage: float | None = None
    channel_util: float | None = None
    air_util_tx: float | None = None
    uptime_s: int | None = None
    position: PositionFix | None = None


@dataclass(frozen=True)
class PositionRow:
    """One ``mesh_positions`` row."""

    node_num: int
    timestamp: str
    lat: float
    lon: float
    altitude: float | None
    precision_bits: int | None
    source: str
    snr: float | None


@dataclass(frozen=True)
class MessageRow:
    """One received ``mesh_messages`` row."""

    timestamp: str
    packet_id: int | None
    from_num: int
    to_num: int
    channel: int
    text: str
    snr: float | None
    rssi: int | None
    hops_away: int | None


@dataclass(frozen=True)
class PacketRecords:
    """Everything one received packet contributes to the mesh tier."""

    node: NodeUpdate
    position: PositionRow | None = None
    message: MessageRow | None = None


def _as_int(value: object) -> int | None:
    """Return ``value`` if it is a real integer, else None."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _as_float(value: object) -> float | None:
    """Return ``value`` as a float if it is a real number, else None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _as_str(value: object) -> str | None:
    """Return ``value`` if it is a non-empty string, else None."""
    return value if isinstance(value, str) and value else None


def _as_mapping(value: object) -> Mapping[str, Any]:
    """Return ``value`` if it is a mapping, else an empty one."""
    return value if isinstance(value, Mapping) else {}


def epoch_to_canonical(value: object, now: datetime) -> str | None:
    """Convert a sender-supplied epoch to canonical text, if it is plausible.

    Args:
        value: Epoch seconds as found in a library dict (any type).
        now: The Pi's current time, the reference for "in the future".

    Returns:
        Canonical ms-UTC text, or None when the value is not a number or falls
        outside the plausible window.
    """
    epoch = _as_float(value)
    if epoch is None:
        return None
    if epoch < MIN_PLAUSIBLE_EPOCH or epoch > now.timestamp() + MAX_FUTURE_SECONDS:
        return None
    return format_canonical(datetime.fromtimestamp(epoch, UTC))


def _position_fix(
    position: Mapping[str, Any], fallback_utc: str | None, now: datetime
) -> PositionFix | None:
    """Build a fix from a library position dict.

    Args:
        position: The ``position`` dict of a node entry or a position packet.
        fallback_utc: Timestamp to use when the position carries no plausible
            fix time of its own.
        now: The Pi's current time.

    Returns:
        The fix, or None when the dict has no usable coordinates or no
        timestamp can be assigned.
    """
    lat_i = _as_int(position.get('latitudeI'))
    lon_i = _as_int(position.get('longitudeI'))
    if lat_i is None or lon_i is None or (lat_i == 0 and lon_i == 0):
        return None
    lat, lon = lat_i / 1e7, lon_i / 1e7
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    timestamp = epoch_to_canonical(position.get('time'), now) or fallback_utc
    if timestamp is None:
        return None
    return PositionFix(lat, lon, _as_float(position.get('altitude')), timestamp)


def _identity_fields(user: Mapping[str, Any]) -> dict[str, Any]:
    """Map a library ``user`` dict to the identity columns of ``NodeUpdate``."""
    if not user:
        return {}
    return {
        'node_id': _as_str(user.get('id')),
        'long_name': _as_str(user.get('longName')),
        'short_name': _as_str(user.get('shortName')),
        'hw_model': _as_str(user.get('hwModel')),
        'role': _as_str(user.get('role')) or DEFAULT_ROLE,
        'public_key': _as_str(user.get('publicKey')),
    }


def _metric_fields(metrics: Mapping[str, Any]) -> dict[str, Any]:
    """Map a library ``deviceMetrics`` dict to the metric columns of ``NodeUpdate``."""
    if not metrics:
        return {}
    return {
        'battery_level': _as_int(metrics.get('batteryLevel')),
        'voltage': _as_float(metrics.get('voltage')),
        'channel_util': _as_float(metrics.get('channelUtilization')),
        'air_util_tx': _as_float(metrics.get('airUtilTx')),
        'uptime_s': _as_int(metrics.get('uptimeSeconds')),
    }


def _hops_away(packet: Mapping[str, Any]) -> int | None:
    """Return how many hops a packet travelled, when the packet can tell.

    ``hopStart`` is absent on a packet the van's own node originated and on
    firmware too old to send it; without it the hop count is unknowable.
    """
    start = _as_int(packet.get('hopStart'))
    if start is None:
        return None
    limit = _as_int(packet.get('hopLimit')) or 0
    return start - limit if limit <= start else None


def node_from_nodedb(node: Mapping[str, Any], now: datetime) -> NodeUpdate | None:
    """Map one entry of the node's own DB to a registry update.

    Args:
        node: A node dict as the library publishes it on ``meshtastic.node.updated``.
        now: The Pi's current time.

    Returns:
        The update, or None when the entry has no node number.
    """
    node_num = _as_int(node.get('num'))
    if not node_num:
        return None
    heard_utc = epoch_to_canonical(node.get('lastHeard'), now)
    return NodeUpdate(
        node_num=node_num,
        heard_utc=heard_utc,
        hops_away=_as_int(node.get('hopsAway')),
        snr=_as_float(node.get('snr')),
        position=_position_fix(_as_mapping(node.get('position')), heard_utc, now),
        **_identity_fields(_as_mapping(node.get('user'))),
        **_metric_fields(_as_mapping(node.get('deviceMetrics'))),
    )


def records_from_packet(packet: Mapping[str, Any], now: datetime) -> PacketRecords | None:
    """Map one received packet to the rows it contributes.

    Every packet with a sender refreshes that node's heard time, SNR, and hop
    count — including one whose payload could not be decrypted. Position,
    node-info, telemetry, and text payloads add their own fields on top.

    Args:
        packet: A packet dict as the library publishes it on ``meshtastic.receive``.
        now: The Pi's current time — the receive time when the packet carries
            no plausible ``rxTime``.

    Returns:
        The records, or None when the packet names no sender.
    """
    from_num = _as_int(packet.get('from'))
    if not from_num:
        return None
    heard_utc = epoch_to_canonical(packet.get('rxTime'), now) or format_canonical(now)
    snr = _as_float(packet.get('rxSnr'))
    hops = _hops_away(packet)
    decoded = _as_mapping(packet.get('decoded'))
    portnum = decoded.get('portnum')

    fields: dict[str, Any] = {}
    position: PositionRow | None = None
    message: MessageRow | None = None

    if portnum == 'NODEINFO_APP':
        fields = _identity_fields(_as_mapping(decoded.get('user')))
    elif portnum == 'TELEMETRY_APP':
        telemetry = _as_mapping(decoded.get('telemetry'))
        fields = _metric_fields(_as_mapping(telemetry.get('deviceMetrics')))
    elif portnum == 'POSITION_APP':
        raw_position = _as_mapping(decoded.get('position'))
        fix = _position_fix(raw_position, heard_utc, now)
        if fix is not None:
            fields = {'position': fix}
            position = PositionRow(
                node_num=from_num,
                timestamp=fix.timestamp,
                lat=fix.lat,
                lon=fix.lon,
                altitude=fix.altitude,
                precision_bits=_as_int(raw_position.get('precisionBits')),
                source=SOURCE_BROADCAST,
                snr=snr,
            )
    elif portnum == 'TEXT_MESSAGE_APP':
        text = _as_str(decoded.get('text'))
        if text is not None:
            message = MessageRow(
                timestamp=heard_utc,
                packet_id=_as_int(packet.get('id')),
                from_num=from_num,
                to_num=_as_int(packet.get('to')) or BROADCAST_NUM,
                channel=_as_int(packet.get('channel')) or 0,
                text=text,
                snr=snr,
                rssi=_as_int(packet.get('rxRssi')),
                hops_away=hops,
            )

    node = NodeUpdate(node_num=from_num, heard_utc=heard_utc, hops_away=hops, snr=snr, **fields)
    return PacketRecords(node=node, position=position, message=message)
