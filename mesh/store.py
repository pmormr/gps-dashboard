"""SQLite writes for the mesh tier (``mesh_nodes`` / ``mesh_positions`` / ``mesh_messages``).

The schema lives in ``api/db.py``. These functions never commit — the listener
commits once per handled event.
"""

from __future__ import annotations

import sqlite3

from mesh.packets import MessageRow, NodeUpdate, PositionRow

# Columns where a NULL in an update means "keep what the row has".
_KEEP_IF_NULL_COLUMNS = (
    'node_id',
    'long_name',
    'short_name',
    'hw_model',
    'role',
    'public_key',
    'hops_away',
    'snr',
    'battery_level',
    'voltage',
    'channel_util',
    'air_util_tx',
    'uptime_s',
)
_POSITION_COLUMNS = ('last_lat', 'last_lon', 'last_alt', 'last_position_utc')

_INSERT_COLUMNS = (
    'node_num',
    *_KEEP_IF_NULL_COLUMNS,
    *_POSITION_COLUMNS,
    'first_heard_utc',
    'last_heard_utc',
)

# A seeded node-DB entry can be older than what a live packet already wrote, so
# the position and the heard time only ever move forward.
_NEWER_POSITION = (
    'excluded.last_position_utc IS NOT NULL AND ('
    'mesh_nodes.last_position_utc IS NULL '
    'OR excluded.last_position_utc >= mesh_nodes.last_position_utc)'
)
_NEWER_HEARD = (
    'excluded.last_heard_utc IS NOT NULL AND ('
    'mesh_nodes.last_heard_utc IS NULL '
    'OR excluded.last_heard_utc >= mesh_nodes.last_heard_utc)'
)

_UPSERT_NODE_SQL = (
    f'INSERT INTO mesh_nodes ({", ".join(_INSERT_COLUMNS)}) '
    f'VALUES ({", ".join("?" for _ in _INSERT_COLUMNS)}) '
    'ON CONFLICT(node_num) DO UPDATE SET '
    + ', '.join(
        [f'{col} = COALESCE(excluded.{col}, mesh_nodes.{col})' for col in _KEEP_IF_NULL_COLUMNS]
        + [
            f'{col} = CASE WHEN {_NEWER_POSITION} THEN excluded.{col} ELSE mesh_nodes.{col} END'
            for col in _POSITION_COLUMNS
        ]
        + [
            f'last_heard_utc = CASE WHEN {_NEWER_HEARD} '
            'THEN excluded.last_heard_utc ELSE mesh_nodes.last_heard_utc END'
        ]
    )
)


def upsert_node(conn: sqlite3.Connection, update: NodeUpdate, now_utc: str) -> None:
    """Insert a node or fold a partial update into its registry row.

    Args:
        conn: Open database connection.
        update: The fields this source knows; ``None`` fields keep the row's value.
        now_utc: Canonical "now", the ``first_heard_utc`` of a brand-new node whose
            update carries no heard time.
    """
    fix = update.position
    conn.execute(
        _UPSERT_NODE_SQL,
        (
            update.node_num,
            *(getattr(update, col) for col in _KEEP_IF_NULL_COLUMNS),
            fix.lat if fix else None,
            fix.lon if fix else None,
            fix.altitude if fix else None,
            fix.timestamp if fix else None,
            update.heard_utc or now_utc,
            update.heard_utc,
        ),
    )


def set_self_node(conn: sqlite3.Connection, node_num: int, now_utc: str) -> None:
    """Mark ``node_num`` as the van's own node, clearing the flag anywhere else.

    Args:
        conn: Open database connection.
        node_num: Node number the TCP API reported as its own.
        now_utc: Canonical "now", the ``first_heard_utc`` if the row is new.
    """
    conn.execute(
        'UPDATE mesh_nodes SET is_self = 0 WHERE is_self = 1 AND node_num != ?', (node_num,)
    )
    conn.execute(
        'INSERT INTO mesh_nodes (node_num, first_heard_utc, is_self) VALUES (?, ?, 1) '
        'ON CONFLICT(node_num) DO UPDATE SET is_self = 1',
        (node_num, now_utc),
    )


def insert_position(conn: sqlite3.Connection, row: PositionRow) -> bool:
    """Append a position unless it repeats the node's previous point.

    Args:
        conn: Open database connection.
        row: The position to store.

    Returns:
        True when a row was written; False when it repeated the node's latest
        stored lat/lon or duplicated an existing ``(node_num, timestamp)``.
    """
    last = conn.execute(
        'SELECT lat, lon FROM mesh_positions WHERE node_num = ? ORDER BY timestamp DESC LIMIT 1',
        (row.node_num,),
    ).fetchone()
    if last is not None and last[0] == row.lat and last[1] == row.lon:
        return False
    cursor = conn.execute(
        'INSERT OR IGNORE INTO mesh_positions '
        '(node_num, timestamp, lat, lon, altitude, precision_bits, source, snr) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        (
            row.node_num,
            row.timestamp,
            row.lat,
            row.lon,
            row.altitude,
            row.precision_bits,
            row.source,
            row.snr,
        ),
    )
    return cursor.rowcount == 1


def insert_message(conn: sqlite3.Connection, row: MessageRow) -> bool:
    """Store a received text message once.

    Args:
        conn: Open database connection.
        row: The message to store.

    Returns:
        True when a row was written; False when ``(from_num, packet_id)`` was
        already stored.
    """
    cursor = conn.execute(
        'INSERT OR IGNORE INTO mesh_messages '
        '(timestamp, packet_id, from_num, to_num, channel, text, snr, rssi, hops_away, direction) '
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'rx')",
        (
            row.timestamp,
            row.packet_id,
            row.from_num,
            row.to_num,
            row.channel,
            row.text,
            row.snr,
            row.rssi,
            row.hops_away,
        ),
    )
    return cursor.rowcount == 1
