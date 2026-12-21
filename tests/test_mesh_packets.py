"""Tests for the pure Meshtastic dict → mesh-row mapping (``mesh/packets.py``).

The fixtures are synthetic but shaped like dicts captured from the van's node
(firmware 2.7.15 through ``meshtastic`` 2.7.11): a node-DB entry, the node's own
once-a-minute telemetry, a relayed position, node info, and a text message.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from mesh.packets import (
    BROADCAST_NUM,
    epoch_to_canonical,
    node_from_nodedb,
    records_from_packet,
)

NOW = datetime(2026, 12, 20, 22, 30, 0, 500000, tzinfo=UTC)
NOW_UTC = '2026-12-20T22:30:00.500Z'
NOW_EPOCH = int(NOW.timestamp())
RX_EPOCH = NOW_EPOCH - 4800
RX_UTC = '2026-12-20T21:10:00.000Z'

SELF_NUM = 1130004092
PEER_NUM = 2349785745


def nodedb_entry() -> dict[str, Any]:
    """A fully populated node-DB entry for a remote node."""
    return {
        'num': PEER_NUM,
        'user': {
            'id': '!8c0f1a91',
            'longName': 'Ridge Relay',
            'shortName': 'RDG',
            'hwModel': 'TRACKER_T1000_E',
            'role': 'CLIENT_MUTE',
            'publicKey': 'cHVibGljLWtleQ==',
            'isUnmessagable': False,
        },
        'position': {
            'latitudeI': 398123456,
            'longitudeI': -1051234567,
            'altitude': 2410,
            'time': NOW_EPOCH - 3600,
            'locationSource': 'LOC_INTERNAL',
            'latitude': 39.8123456,
            'longitude': -105.1234567,
        },
        'snr': -13.25,
        'lastHeard': NOW_EPOCH - 600,
        'deviceMetrics': {
            'batteryLevel': 101,
            'voltage': 4.202,
            'channelUtilization': 16.088333,
            'airUtilTx': 0.724,
            'uptimeSeconds': 4490369,
        },
        'hopsAway': 4,
    }


def position_packet() -> dict[str, Any]:
    """A position broadcast relayed two hops to the van."""
    return {
        'from': PEER_NUM,
        'to': BROADCAST_NUM,
        'decoded': {
            'portnum': 'POSITION_APP',
            'position': {
                'latitudeI': 398123456,
                'longitudeI': -1051234567,
                'altitude': 506,
                'time': NOW_EPOCH - 5,
                'precisionBits': 13,
            },
        },
        'id': 912345678,
        'rxTime': NOW_EPOCH,
        'rxSnr': -15.75,
        'rxRssi': -121,
        'hopLimit': 5,
        'hopStart': 7,
    }


def test_epoch_to_canonical_accepts_a_plausible_time() -> None:
    """A recent whole-second epoch becomes fixed-width ms-UTC text."""
    assert epoch_to_canonical(NOW_EPOCH, NOW) == '2026-12-20T22:30:00.000Z'


def test_epoch_to_canonical_rejects_implausible_values() -> None:
    """Unset clocks, future clocks, and non-numbers all yield None."""
    assert epoch_to_canonical(0, NOW) is None
    assert epoch_to_canonical(1_000_000, NOW) is None
    assert epoch_to_canonical(NOW_EPOCH + 3600, NOW) is None
    assert epoch_to_canonical('1797805278', NOW) is None
    assert epoch_to_canonical(True, NOW) is None
    assert epoch_to_canonical(None, NOW) is None


def test_nodedb_entry_maps_every_field() -> None:
    """A full node-DB entry fills identity, metrics, link, and position."""
    update = node_from_nodedb(nodedb_entry(), NOW)

    assert update is not None
    assert update.node_num == PEER_NUM
    assert update.heard_utc == '2026-12-20T22:20:00.000Z'
    assert (update.node_id, update.long_name, update.short_name) == (
        '!8c0f1a91',
        'Ridge Relay',
        'RDG',
    )
    assert (update.hw_model, update.role) == ('TRACKER_T1000_E', 'CLIENT_MUTE')
    assert update.public_key == 'cHVibGljLWtleQ=='
    assert (update.hops_away, update.snr) == (4, -13.25)
    assert (update.battery_level, update.uptime_s) == (101, 4490369)
    assert update.position is not None
    assert update.position.lat == 39.8123456
    assert update.position.lon == -105.1234567
    assert update.position.altitude == 2410.0
    assert update.position.timestamp == '2026-12-20T21:30:00.000Z'


def test_nodedb_role_defaults_to_client_when_omitted() -> None:
    """Protobuf drops the default role from the dict; it means CLIENT."""
    entry = nodedb_entry()
    del entry['user']['role']

    update = node_from_nodedb(entry, NOW)

    assert update is not None
    assert update.role == 'CLIENT'


def test_nodedb_position_without_time_falls_back_to_last_heard() -> None:
    """A timeless position is dated by when the node was last heard."""
    entry = nodedb_entry()
    del entry['position']['time']

    update = node_from_nodedb(entry, NOW)

    assert update is not None
    assert update.position is not None
    assert update.position.timestamp == update.heard_utc


def test_nodedb_position_without_coordinates_is_dropped() -> None:
    """The van's own entry carries only a time when it has no fix."""
    entry = {'num': SELF_NUM, 'position': {'time': NOW_EPOCH}, 'lastHeard': NOW_EPOCH}

    update = node_from_nodedb(entry, NOW)

    assert update is not None
    assert update.position is None
    assert update.role is None
    assert update.hops_away is None


def test_nodedb_entry_without_a_number_is_rejected() -> None:
    """An entry that names no node cannot be stored."""
    assert node_from_nodedb({'user': {'id': '!00000000'}}, NOW) is None
    assert node_from_nodedb({'num': 0}, NOW) is None


def test_position_packet_yields_a_row_and_a_node_update() -> None:
    """A relayed position gives a time-series row plus the registry update."""
    records = records_from_packet(position_packet(), NOW)

    assert records is not None
    row = records.position
    assert row is not None
    assert (row.node_num, row.source, row.precision_bits) == (PEER_NUM, 'broadcast', 13)
    assert (row.lat, row.lon, row.altitude) == (39.8123456, -105.1234567, 506.0)
    assert row.timestamp == '2026-12-20T22:29:55.000Z'
    assert row.snr == -15.75
    assert records.node.heard_utc == '2026-12-20T22:30:00.000Z'
    assert records.node.hops_away == 2
    assert records.node.position is not None
    assert records.node.position.timestamp == row.timestamp
    assert records.message is None


def test_replayed_packet_is_dated_by_when_the_node_heard_it() -> None:
    """A backlog packet replayed on connect keeps its original receive time."""
    packet = position_packet()
    packet['rxTime'] = RX_EPOCH
    del packet['decoded']['position']['time']

    records = records_from_packet(packet, NOW)

    assert records is not None
    assert records.node.heard_utc == RX_UTC
    assert records.position is not None
    assert records.position.timestamp == RX_UTC


def test_packet_without_a_plausible_receive_time_uses_the_pi_clock() -> None:
    """A node with no clock reports rxTime 0 or omits it; the Pi dates the packet."""
    for rx_time in (None, 0, NOW_EPOCH + 3600):
        packet = position_packet()
        del packet['decoded']['position']['time']
        if rx_time is None:
            del packet['rxTime']
        else:
            packet['rxTime'] = rx_time

        records = records_from_packet(packet, NOW)

        assert records is not None
        assert records.node.heard_utc == NOW_UTC
        assert records.position is not None
        assert records.position.timestamp == NOW_UTC


def test_position_packet_at_null_island_is_not_a_position() -> None:
    """A 0,0 fix is an unset position, not a place."""
    packet = position_packet()
    packet['decoded']['position'].update(latitudeI=0, longitudeI=0)

    records = records_from_packet(packet, NOW)

    assert records is not None
    assert records.position is None
    assert records.node.position is None
    assert records.node.heard_utc == '2026-12-20T22:30:00.000Z'


def test_own_telemetry_packet_updates_metrics_without_link_fields() -> None:
    """The node's own telemetry has no SNR or hop start to report."""
    packet = {
        'from': SELF_NUM,
        'to': BROADCAST_NUM,
        'decoded': {
            'portnum': 'TELEMETRY_APP',
            'telemetry': {
                'time': NOW_EPOCH,
                'deviceMetrics': {
                    'batteryLevel': 0,
                    'voltage': 8.178,
                    'channelUtilization': 0.0,
                    'airUtilTx': 0.2624,
                    'uptimeSeconds': 1391500,
                },
            },
        },
        'id': 5550001,
        'rxTime': NOW_EPOCH,
        'hopLimit': 3,
    }

    records = records_from_packet(packet, NOW)

    assert records is not None
    node = records.node
    assert (node.battery_level, node.voltage, node.uptime_s) == (0, 8.178, 1391500)
    assert (node.channel_util, node.air_util_tx) == (0.0, 0.2624)
    assert node.snr is None
    assert node.hops_away is None
    assert records.position is None


def test_environment_telemetry_changes_no_metrics() -> None:
    """Only device metrics map to the registry; other telemetry is heard-only."""
    packet = {
        'from': PEER_NUM,
        'decoded': {
            'portnum': 'TELEMETRY_APP',
            'telemetry': {'environmentMetrics': {'temperature': 21.5}},
        },
        'rxSnr': 6.0,
    }

    records = records_from_packet(packet, NOW)

    assert records is not None
    assert records.node.battery_level is None
    assert records.node.snr == 6.0


def test_nodeinfo_packet_updates_identity() -> None:
    """A node-info broadcast carries the sender's names, hardware, and role."""
    packet = {
        'from': PEER_NUM,
        'to': BROADCAST_NUM,
        'decoded': {
            'portnum': 'NODEINFO_APP',
            'user': {'id': '!8c0f1a91', 'longName': 'Ridge Relay', 'shortName': 'RDG'},
        },
        'rxSnr': 3.5,
        'hopLimit': 3,
        'hopStart': 3,
    }

    records = records_from_packet(packet, NOW)

    assert records is not None
    assert records.node.long_name == 'Ridge Relay'
    assert records.node.role == 'CLIENT'
    assert records.node.hops_away == 0


def test_text_packet_yields_a_message_row() -> None:
    """A direct message keeps its addressing, channel, and link quality."""
    packet = {
        'from': PEER_NUM,
        'to': SELF_NUM,
        'channel': 1,
        'decoded': {'portnum': 'TEXT_MESSAGE_APP', 'text': 'at the saddle, all good'},
        'id': 77001122,
        'rxSnr': 9.25,
        'rxRssi': -88,
        'hopStart': 3,
    }

    records = records_from_packet(packet, NOW)

    assert records is not None
    message = records.message
    assert message is not None
    assert (message.from_num, message.to_num, message.channel) == (PEER_NUM, SELF_NUM, 1)
    assert message.text == 'at the saddle, all good'
    assert (message.packet_id, message.snr, message.rssi) == (77001122, 9.25, -88)
    assert message.timestamp == NOW_UTC
    assert message.hops_away == 3


def test_text_packet_on_the_primary_channel_defaults_channel_and_destination() -> None:
    """Protobuf omits channel 0, and the library reports a missing ``to`` as 0."""
    packet = {
        'from': PEER_NUM,
        'to': 0,
        'decoded': {'portnum': 'TEXT_MESSAGE_APP', 'text': 'hello mesh'},
    }

    records = records_from_packet(packet, NOW)

    assert records is not None
    assert records.message is not None
    assert records.message.channel == 0
    assert records.message.to_num == BROADCAST_NUM
    assert records.message.packet_id is None


def test_undecodable_text_is_not_stored_as_a_message() -> None:
    """A text packet whose payload was not valid UTF-8 has no ``text`` key."""
    packet = {'from': PEER_NUM, 'decoded': {'portnum': 'TEXT_MESSAGE_APP'}}

    records = records_from_packet(packet, NOW)

    assert records is not None
    assert records.message is None


def test_encrypted_packet_still_refreshes_the_sender() -> None:
    """A packet on a channel we lack the key for still proves the node is alive."""
    packet = {
        'from': PEER_NUM,
        'to': BROADCAST_NUM,
        'encrypted': '<opaque>',
        'rxSnr': -4.0,
        'hopLimit': 2,
        'hopStart': 3,
    }

    records = records_from_packet(packet, NOW)

    assert records is not None
    assert records.node.heard_utc == NOW_UTC
    assert (records.node.snr, records.node.hops_away) == (-4.0, 1)
    assert records.position is None
    assert records.message is None


def test_hop_limit_above_hop_start_is_unknown() -> None:
    """An inconsistent hop pair is reported as unknown, not negative."""
    packet = {'from': PEER_NUM, 'hopLimit': 5, 'hopStart': 3}

    records = records_from_packet(packet, NOW)

    assert records is not None
    assert records.node.hops_away is None


def test_packet_without_a_sender_is_rejected() -> None:
    """The library reports an unknown sender as 0; nothing can be stored for it."""
    assert records_from_packet({'from': 0, 'to': BROADCAST_NUM}, NOW) is None
    assert records_from_packet({}, NOW) is None
