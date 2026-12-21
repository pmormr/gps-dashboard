"""Mesh listener daemon — the sole client of the van node's Meshtastic TCP API.

Holds one long-lived connection to the node (``GPS_MESH_HOST``, port 4403) and
writes what it hears into the mesh tier: the node registry, a position time
series, and received text. A standalone SQLite writer like the GPS logger — not
on the MQTT bus, no Flask.

Threading: the ``meshtastic`` library delivers everything through pubsub
callbacks on its own thread. ``EventBridge`` only enqueues; the main thread
drains the queue and is the single database writer.

Reconnect: the library retries a dropped socket once by itself and reports
``meshtastic.connection.lost`` when that fails, which ends the session here.
A staleness watchdog covers the case the library cannot see — a socket that
stays open but goes silent. The node pushes its own device telemetry to the API
about once a minute even on a dead-quiet mesh, so silence for
``STALE_RECONNECT_SECONDS`` means the link, not the mesh.
"""

from __future__ import annotations

import contextlib
import os
import queue
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from meshtastic.tcp_interface import TCPInterface
from pubsub import pub

from api.db import get_connection, init_db
from common.timefmt import format_canonical
from mesh.packets import node_from_nodedb, records_from_packet
from mesh.store import insert_message, insert_position, set_self_node, upsert_node

MESH_HOST = os.environ.get('GPS_MESH_HOST', '192.168.42.179')
MESH_PORT = int(os.environ.get('GPS_MESH_PORT', '4403'))

CONFIG_TIMEOUT_SECONDS = 60
HEARTBEAT_SECONDS = 60
STALE_RECONNECT_SECONDS = 300
RECONNECT_MIN_SECONDS = 5
RECONNECT_MAX_SECONDS = 60
QUEUE_POLL_SECONDS = 1.0

EventKind = Literal['node', 'packet', 'lost']


@dataclass(frozen=True)
class MeshEvent:
    """One library callback, queued for the main thread."""

    kind: EventKind
    payload: Any
    interface: Any


class EventBridge:
    """Funnels the library's pubsub callbacks onto one queue.

    pypubsub holds its listeners by weak reference, so the daemon must keep this
    object alive for as long as it wants events — a listener that is only
    referenced by the subscription is silently dropped.
    """

    def __init__(self) -> None:
        """Subscribe to node-DB updates, received packets, and connection loss."""
        self.events: queue.Queue[MeshEvent] = queue.Queue()
        pub.subscribe(self.on_node, 'meshtastic.node.updated')
        pub.subscribe(self.on_packet, 'meshtastic.receive')
        pub.subscribe(self.on_lost, 'meshtastic.connection.lost')

    def on_node(self, node: Any, interface: Any) -> None:
        """Queue a node-DB entry (copied — the library keeps mutating its own dict)."""
        self.events.put(MeshEvent('node', dict(node), interface))

    def on_packet(self, packet: Any, interface: Any) -> None:
        """Queue a received packet."""
        self.events.put(MeshEvent('packet', packet, interface))

    def on_lost(self, interface: Any) -> None:
        """Queue a connection-lost notice."""
        self.events.put(MeshEvent('lost', None, interface))


@dataclass
class ListenerStats:
    """Counters for the current heartbeat window."""

    node_updates: int = 0
    packets: int = 0
    positions: int = 0
    messages: int = 0
    unmapped: int = 0

    def reset_window(self) -> None:
        """Zero every counter at the start of a new heartbeat window."""
        self.node_updates = 0
        self.packets = 0
        self.positions = 0
        self.messages = 0
        self.unmapped = 0

    def heartbeat_line(self, rx_age: float) -> str:
        """Format the journal heartbeat.

        Args:
            rx_age: Seconds since anything last arrived from the node.

        Returns:
            One log line summarising the window.
        """
        return (
            f'Mesh heartbeat: {self.packets} packets, {self.positions} positions, '
            f'{self.messages} messages, {self.node_updates} node updates, '
            f'{self.unmapped} unmapped, last rx {rx_age:.0f}s ago'
        )


def handle_event(
    conn: sqlite3.Connection, event: MeshEvent, stats: ListenerStats, now: datetime
) -> None:
    """Write one node or packet event into the mesh tier and commit.

    Args:
        conn: Open database connection.
        event: A ``node`` or ``packet`` event; any other kind is ignored.
        stats: Window counters to update.
        now: The Pi's current time — the receive time for a packet.
    """
    now_utc = format_canonical(now)
    if event.kind == 'node':
        update = node_from_nodedb(event.payload, now)
        if update is None:
            stats.unmapped += 1
            return
        upsert_node(conn, update, now_utc)
        stats.node_updates += 1
    elif event.kind == 'packet':
        records = records_from_packet(event.payload, now)
        if records is None:
            stats.unmapped += 1
            return
        upsert_node(conn, records.node, now_utc)
        if records.position is not None and insert_position(conn, records.position):
            stats.positions += 1
        if records.message is not None and insert_message(conn, records.message):
            stats.messages += 1
        stats.packets += 1
    conn.commit()


def close_interface(interface: Any) -> None:
    """Close an interface and make sure its heartbeat timer dies with it.

    The library can arm a fresh heartbeat timer concurrently with ``close()``;
    left alone it re-arms itself every five minutes for the life of the process.
    """
    with contextlib.suppress(Exception):
        interface.close()
    timer = getattr(interface, 'heartbeatTimer', None)
    if timer is not None:
        timer.cancel()


def run_session(conn: sqlite3.Connection, bridge: EventBridge, stats: ListenerStats) -> None:
    """Hold one connection to the node until it drops or goes silent.

    Args:
        conn: Open database connection.
        bridge: The process-lifetime event queue.
        stats: Window counters, carried across sessions.

    Raises:
        ConnectionError: The library reported the connection lost.
        TimeoutError: Nothing arrived for ``STALE_RECONNECT_SECONDS``.
    """
    interface = TCPInterface(MESH_HOST, portNumber=MESH_PORT, timeout=CONFIG_TIMEOUT_SECONDS)
    try:
        my_info = interface.myInfo
        self_num = my_info.my_node_num if my_info is not None else None
        if self_num:
            set_self_node(conn, self_num, format_canonical(datetime.now(UTC)))
            conn.commit()
        print(f'Mesh listener connected to {MESH_HOST}:{MESH_PORT} (node {self_num})', flush=True)

        last_rx = last_heartbeat = time.monotonic()
        while True:
            try:
                event = bridge.events.get(timeout=QUEUE_POLL_SECONDS)
            except queue.Empty:
                event = None
            now = time.monotonic()

            if event is not None and event.kind == 'lost':
                # A late notice from a previous session's interface is not ours.
                if event.interface is interface:
                    raise ConnectionError('node connection lost')
            elif event is not None:
                handle_event(conn, event, stats, datetime.now(UTC))
                last_rx = now

            if now - last_rx > STALE_RECONNECT_SECONDS:
                raise TimeoutError(f'nothing from the node for {STALE_RECONNECT_SECONDS}s')
            if now - last_heartbeat >= HEARTBEAT_SECONDS:
                print(stats.heartbeat_line(now - last_rx), flush=True)
                stats.reset_window()
                last_heartbeat = now
    finally:
        close_interface(interface)


def main() -> None:
    """Run the listener, reconnecting to the node with backoff on any failure."""
    conn = get_connection()
    init_db(conn)
    bridge = EventBridge()
    stats = ListenerStats()
    delay = RECONNECT_MIN_SECONDS

    print('Mesh listener started', flush=True)
    try:
        while True:
            started = time.monotonic()
            try:
                run_session(conn, bridge, stats)
            except Exception as e:
                if time.monotonic() - started > RECONNECT_MAX_SECONDS:
                    delay = RECONNECT_MIN_SECONDS
                print(f'Mesh error: {e}, reconnecting in {delay}s', file=sys.stderr, flush=True)
                time.sleep(delay)
                delay = min(delay * 2, RECONNECT_MAX_SECONDS)
    except KeyboardInterrupt:
        print('Mesh listener stopped', flush=True)


if __name__ == '__main__':
    main()
