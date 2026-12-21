"""Tests for the mesh-tier writes (``mesh/store.py``) and the listener's event handler.

Guards the registry's merge rules — a partial update never erases what an
earlier one wrote, and a stale node-DB seed never rolls a live value backwards —
plus position/message dedup and the single ``is_self`` row.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest

from api.db import init_db
from mesh.listener import ListenerStats, MeshEvent, handle_event
from mesh.packets import MessageRow, NodeUpdate, PositionFix, PositionRow
from mesh.store import insert_message, insert_position, set_self_node, upsert_node

NOW = datetime(2026, 12, 20, 22, 30, 0, tzinfo=UTC)
NOW_UTC = '2026-12-20T22:30:00.000Z'
EARLIER_UTC = '2026-12-20T21:00:00.000Z'
LATER_UTC = '2026-12-20T23:00:00.000Z'

NODE = 2349785745
OTHER = 3663488203


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    """An in-memory SQLite DB with the full schema initialised."""
    connection = sqlite3.connect(':memory:')
    connection.row_factory = sqlite3.Row
    init_db(connection)
    yield connection
    connection.close()


def node_row(conn: sqlite3.Connection, node_num: int = NODE) -> sqlite3.Row:
    """Fetch one registry row."""
    row = conn.execute('SELECT * FROM mesh_nodes WHERE node_num = ?', (node_num,)).fetchone()
    assert row is not None
    return row


def position_row(timestamp: str, lat: float = 39.8, lon: float = -105.1) -> PositionRow:
    """Build a position row for ``NODE``."""
    return PositionRow(
        node_num=NODE,
        timestamp=timestamp,
        lat=lat,
        lon=lon,
        altitude=2400.0,
        precision_bits=32,
        source='broadcast',
        snr=5.0,
    )


def message_row(packet_id: int | None, text: str = 'hello') -> MessageRow:
    """Build a received message from ``NODE``."""
    return MessageRow(
        timestamp=NOW_UTC,
        packet_id=packet_id,
        from_num=NODE,
        to_num=OTHER,
        channel=0,
        text=text,
        snr=4.0,
        rssi=-90,
        hops_away=1,
    )


def test_upsert_inserts_a_new_node(conn: sqlite3.Connection) -> None:
    """A first update creates the row and stamps first-heard from its heard time."""
    upsert_node(conn, NodeUpdate(NODE, heard_utc=EARLIER_UTC, long_name='Ridge Relay'), NOW_UTC)

    row = node_row(conn)
    assert row['long_name'] == 'Ridge Relay'
    assert row['first_heard_utc'] == EARLIER_UTC
    assert row['last_heard_utc'] == EARLIER_UTC
    assert row['is_self'] == 0


def test_upsert_without_heard_time_stamps_first_heard_from_now(conn: sqlite3.Connection) -> None:
    """A node entry the node never dated is first-heard now and last-heard never."""
    upsert_node(conn, NodeUpdate(NODE), NOW_UTC)

    row = node_row(conn)
    assert row['first_heard_utc'] == NOW_UTC
    assert row['last_heard_utc'] is None


def test_partial_update_keeps_existing_fields(conn: sqlite3.Connection) -> None:
    """A telemetry-only update leaves identity alone, and vice versa."""
    upsert_node(
        conn,
        NodeUpdate(NODE, heard_utc=EARLIER_UTC, long_name='Ridge Relay', role='ROUTER'),
        NOW_UTC,
    )
    upsert_node(conn, NodeUpdate(NODE, heard_utc=NOW_UTC, battery_level=87, snr=-3.5), NOW_UTC)

    row = node_row(conn)
    assert (row['long_name'], row['role']) == ('Ridge Relay', 'ROUTER')
    assert (row['battery_level'], row['snr']) == (87, -3.5)
    assert row['first_heard_utc'] == EARLIER_UTC
    assert row['last_heard_utc'] == NOW_UTC


def test_zero_valued_fields_overwrite(conn: sqlite3.Connection) -> None:
    """Zero hops and a zero battery are real values, not "no change"."""
    upsert_node(conn, NodeUpdate(NODE, hops_away=3, battery_level=50), NOW_UTC)
    upsert_node(conn, NodeUpdate(NODE, hops_away=0, battery_level=0), NOW_UTC)

    row = node_row(conn)
    assert (row['hops_away'], row['battery_level']) == (0, 0)


def test_stale_seed_never_rolls_heard_time_or_position_back(conn: sqlite3.Connection) -> None:
    """A node-DB entry older than a live packet keeps the live heard time and fix."""
    live_fix = PositionFix(39.9, -105.2, 2500.0, NOW_UTC)
    stale_fix = PositionFix(39.1, -105.9, 1800.0, EARLIER_UTC)
    upsert_node(conn, NodeUpdate(NODE, heard_utc=NOW_UTC, position=live_fix), NOW_UTC)
    upsert_node(conn, NodeUpdate(NODE, heard_utc=EARLIER_UTC, position=stale_fix), NOW_UTC)

    row = node_row(conn)
    assert row['last_heard_utc'] == NOW_UTC
    assert (row['last_lat'], row['last_lon'], row['last_alt']) == (39.9, -105.2, 2500.0)
    assert row['last_position_utc'] == NOW_UTC


def test_newer_position_replaces_all_four_columns(conn: sqlite3.Connection) -> None:
    """A newer fix without altitude clears the old altitude rather than mixing fixes."""
    upsert_node(
        conn, NodeUpdate(NODE, position=PositionFix(39.1, -105.9, 1800.0, EARLIER_UTC)), NOW_UTC
    )
    upsert_node(
        conn, NodeUpdate(NODE, position=PositionFix(39.9, -105.2, None, LATER_UTC)), NOW_UTC
    )

    row = node_row(conn)
    assert (row['last_lat'], row['last_lon'], row['last_alt']) == (39.9, -105.2, None)
    assert row['last_position_utc'] == LATER_UTC


def test_update_without_position_keeps_the_last_fix(conn: sqlite3.Connection) -> None:
    """A packet with no position leaves the stored fix untouched."""
    upsert_node(
        conn, NodeUpdate(NODE, position=PositionFix(39.1, -105.9, 1800.0, EARLIER_UTC)), NOW_UTC
    )
    upsert_node(conn, NodeUpdate(NODE, heard_utc=NOW_UTC, snr=1.0), NOW_UTC)

    row = node_row(conn)
    assert (row['last_lat'], row['last_position_utc']) == (39.1, EARLIER_UTC)


def test_set_self_node_moves_the_flag(conn: sqlite3.Connection) -> None:
    """Exactly one row is the van's node, and re-marking keeps that row's data."""
    upsert_node(conn, NodeUpdate(NODE, long_name='Old van node'), NOW_UTC)
    set_self_node(conn, NODE, NOW_UTC)
    set_self_node(conn, OTHER, NOW_UTC)

    assert node_row(conn, NODE)['is_self'] == 0
    assert node_row(conn, NODE)['long_name'] == 'Old van node'
    assert node_row(conn, OTHER)['is_self'] == 1
    assert node_row(conn, OTHER)['first_heard_utc'] == NOW_UTC


def test_insert_position_skips_a_repeat_of_the_previous_point(conn: sqlite3.Connection) -> None:
    """A fixed node rebroadcasting the same point stores it once."""
    assert insert_position(conn, position_row(EARLIER_UTC)) is True
    assert insert_position(conn, position_row(NOW_UTC)) is False
    assert insert_position(conn, position_row(LATER_UTC, lat=39.81)) is True

    count = conn.execute('SELECT COUNT(*) FROM mesh_positions').fetchone()[0]
    assert count == 2


def test_insert_position_stores_a_return_to_an_earlier_point(conn: sqlite3.Connection) -> None:
    """Only the immediately previous point suppresses a repeat."""
    assert insert_position(conn, position_row(EARLIER_UTC)) is True
    assert insert_position(conn, position_row(NOW_UTC, lat=39.81)) is True
    assert insert_position(conn, position_row(LATER_UTC)) is True


def test_insert_position_ignores_a_duplicate_timestamp(conn: sqlite3.Connection) -> None:
    """The same fix time for the same node is stored once."""
    assert insert_position(conn, position_row(NOW_UTC, lat=39.81)) is True
    assert insert_position(conn, position_row(NOW_UTC, lat=39.82)) is False


def test_insert_message_dedups_on_sender_and_packet_id(conn: sqlite3.Connection) -> None:
    """A replayed packet is stored once; packets without an id never collide."""
    assert insert_message(conn, message_row(1001)) is True
    assert insert_message(conn, message_row(1001, text='replayed')) is False
    assert insert_message(conn, message_row(None)) is True
    assert insert_message(conn, message_row(None)) is True

    rows = conn.execute('SELECT text, direction, status FROM mesh_messages ORDER BY id').fetchall()
    assert [tuple(r) for r in rows] == [('hello', 'rx', None)] * 3


def test_handle_event_writes_a_position_packet(conn: sqlite3.Connection) -> None:
    """A packet event lands in the registry and the time series and is counted."""
    stats = ListenerStats()
    packet = {
        'from': NODE,
        'decoded': {
            'portnum': 'POSITION_APP',
            'position': {'latitudeI': 398000000, 'longitudeI': -1051000000},
        },
        'rxSnr': 2.0,
    }

    handle_event(conn, MeshEvent('packet', packet, None), stats, NOW)
    handle_event(conn, MeshEvent('packet', packet, None), stats, NOW)

    assert (stats.packets, stats.positions, stats.unmapped) == (2, 1, 0)
    assert node_row(conn)['last_lat'] == 39.8
    assert conn.execute('SELECT COUNT(*) FROM mesh_positions').fetchone()[0] == 1
    assert conn.in_transaction is False


def test_handle_event_writes_a_node_entry_and_counts_unmapped(conn: sqlite3.Connection) -> None:
    """A node-DB event upserts the registry; an unusable event is only counted."""
    stats = ListenerStats()

    handle_event(conn, MeshEvent('node', {'num': NODE, 'hopsAway': 2}, None), stats, NOW)
    handle_event(conn, MeshEvent('node', {}, None), stats, NOW)
    handle_event(conn, MeshEvent('packet', {'from': 0}, None), stats, NOW)

    assert (stats.node_updates, stats.unmapped) == (1, 2)
    assert node_row(conn)['hops_away'] == 2
