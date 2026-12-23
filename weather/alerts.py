"""Rolling alert history — what was in the active-alerts feed, and when.

The keep-latest snapshot (``weather/vector.py``) answers "which alerts are
active now"; a playhead over a past window needs "which were active at ``t``".
Every fetch of the active feed is folded into a small SQLite store beside the
snapshot, keyed by alert id:

* An alert's interval starts when it was **sent** (an issued alert is on the
  public map at once, whatever its ``onset``) and ends at its ``ends`` (else
  ``expires``).
* An alert that leaves the feed before that end — cancelled, or superseded by
  an update, which arrives under a new id — is stamped ``removed_ms`` with the
  last fetch that still carried it, so its drawn interval is
  ``start … min(end, removed)``. Off-grid that understates an alert that
  outlived the gap: the store claims only what a fetch saw.
* Features are stored verbatim (zone-only alerts with null geometry included —
  upstream keeps ~7 days, so this is the only long copy); queries return the
  geometry-bearing ones with slim properties.

The store is a sidecar file in the weather archive directory, off the main DB
and outside the backup path: one short write transaction per fetch, read-only
queries from the web app. An alert's content never changes under its id, so a
fetch writes only the rows that are new or just removed.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from weather import registry
from weather.archive import duration_ms
from weather.registry import VectorLayer

_SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    id TEXT PRIMARY KEY,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    removed_ms INTEGER,
    has_geometry INTEGER NOT NULL,
    feature TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS alerts_end ON alerts (end_ms);
CREATE TABLE IF NOT EXISTS ingest_state (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
"""

#: The upstream properties a drawn polygon needs (color, popup).
_SLIM_PROPERTIES = ('event', 'severity', 'headline', 'areaDesc')

#: ``ingest_state`` key: epoch-ms of the last successful ingest.
_LAST_INGEST = 'last_ingest_ms'


@dataclass(frozen=True)
class IngestResult:
    """What one ingest changed.

    Attributes:
        seen: Features in the fetched collection that carried an id + interval.
        added: Alerts new to the store.
        removed: Alerts stamped as having left the feed early.
        pruned: Alerts dropped past the retention window.
    """

    seen: int
    added: int
    removed: int
    pruned: int


@dataclass(frozen=True)
class StoreSummary:
    """The store at a glance (the ``/data`` freshness probe).

    Attributes:
        alerts: Alerts held.
        with_geometry: How many of them carry a polygon.
        oldest_ms: The earliest interval start held, or None when empty.
        last_ingest_ms: The last successful ingest, or None before the first.
    """

    alerts: int
    with_geometry: int
    oldest_ms: int | None
    last_ingest_ms: int | None


def store_path(layer_id: str) -> Path:
    """Path to a vector layer's alert-history store."""
    return registry.layer_dir(layer_id) / 'history.db'


def _iso_ms(value: object) -> int | None:
    """Parse an ISO-8601 timestamp (with offset) to epoch-ms, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return round(moment.timestamp() * 1000)


def feature_interval(feature: dict[str, Any]) -> tuple[str, int, int] | None:
    """An alert feature's id and ``(start_ms, end_ms)`` interval (pure).

    Args:
        feature: One GeoJSON Feature of the active-alerts collection.

    Returns:
        ``(id, start_ms, end_ms)``, or None when the feature has no id or no
        usable start/end (it cannot be placed on a time axis).
    """
    props = feature.get('properties')
    if not isinstance(props, dict):
        return None
    alert_id = props.get('id') or feature.get('id')
    if not isinstance(alert_id, str) or not alert_id:
        return None
    start = next(
        (
            ms
            for key in ('sent', 'effective', 'onset')
            if (ms := _iso_ms(props.get(key))) is not None
        ),
        None,
    )
    end = _iso_ms(props.get('ends'))
    if end is None:
        end = _iso_ms(props.get('expires'))
    if start is None or end is None:
        return None
    return alert_id, start, end


@contextmanager
def _connect(path: Path, *, readonly: bool) -> Iterator[sqlite3.Connection]:
    """Open the store, closing it on exit (a busy peer is waited out)."""
    if readonly:
        conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=5.0)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=30.0)
    try:
        yield conn
    finally:
        conn.close()


def _state(conn: sqlite3.Connection, key: str) -> int | None:
    """Read one ``ingest_state`` value."""
    row = conn.execute('SELECT value FROM ingest_state WHERE key = ?', (key,)).fetchone()
    return int(row[0]) if row else None


def ingest(layer: VectorLayer, collection: dict[str, Any], now_ms: int) -> IngestResult:
    """Fold one fetch of the active feed into the layer's history.

    Args:
        layer: The vector layer (store location + history window).
        collection: The fetched FeatureCollection (the whole active feed).
        now_ms: When it was fetched (epoch-ms).

    Returns:
        What changed.

    Raises:
        ValueError: The layer keeps no history.
    """
    retention = layer.history
    if retention is None:
        raise ValueError(f'layer {layer.id} keeps no history')
    placed: dict[str, tuple[int, int, dict[str, Any]]] = {}
    for feature in collection.get('features', []):
        if not isinstance(feature, dict):
            continue
        interval = feature_interval(feature)
        if interval:
            placed[interval[0]] = (interval[1], interval[2], feature)

    with _connect(store_path(layer.id), readonly=False) as conn:
        conn.executescript(_SCHEMA)
        with conn:
            previous = _state(conn, _LAST_INGEST)
            known = {row[0] for row in conn.execute('SELECT id FROM alerts')}
            fresh = [
                (
                    alert_id,
                    start,
                    end,
                    int(feature.get('geometry') is not None),
                    json.dumps(feature),
                )
                for alert_id, (start, end, feature) in placed.items()
                if alert_id not in known
            ]
            conn.executemany(
                'INSERT INTO alerts (id, start_ms, end_ms, has_geometry, feature) '
                'VALUES (?, ?, ?, ?, ?)',
                fresh,
            )
            # An alert back in the feed after being stamped removed was never
            # really gone (a partial upstream reply) — clear the stamp.
            returned = [(alert_id,) for alert_id in placed if alert_id in known]
            conn.executemany(
                'UPDATE alerts SET removed_ms = NULL WHERE id = ? AND removed_ms IS NOT NULL',
                returned,
            )
            removed = 0
            if previous is not None:
                # Should still be running, yet absent from this fetch. The
                # previous fetch carried it (or it would already be stamped),
                # so that is the last moment it is known to have been active.
                candidates = conn.execute(
                    'SELECT id FROM alerts WHERE removed_ms IS NULL AND end_ms > ?', (now_ms,)
                ).fetchall()
                gone = [(previous, row[0]) for row in candidates if row[0] not in placed]
                conn.executemany('UPDATE alerts SET removed_ms = ? WHERE id = ?', gone)
                removed = len(gone)
            cutoff = now_ms - duration_ms(retention)
            pruned = conn.execute(
                'DELETE FROM alerts WHERE MIN(end_ms, COALESCE(removed_ms, end_ms)) < ?', (cutoff,)
            ).rowcount
            conn.execute(
                'INSERT INTO ingest_state (key, value) VALUES (?, ?) '
                'ON CONFLICT (key) DO UPDATE SET value = excluded.value',
                (_LAST_INGEST, now_ms),
            )
    return IngestResult(seen=len(placed), added=len(fresh), removed=removed, pruned=pruned)


def _slim(feature: dict[str, Any], alert_id: str, start_ms: int, end_ms: int) -> dict[str, Any]:
    """A stored feature reduced to what the map draws, with its interval."""
    props = feature.get('properties') or {}
    return {
        'type': 'Feature',
        'geometry': feature.get('geometry'),
        'properties': {
            'id': alert_id,
            **{key: props.get(key) for key in _SLIM_PROPERTIES},
            'start_ms': start_ms,
            'end_ms': end_ms,
        },
    }


def query(layer_id: str, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
    """Polygon alerts whose drawn interval overlaps a span, oldest first.

    Args:
        layer_id: The vector layer id.
        start_ms: Span start (epoch-ms, inclusive).
        end_ms: Span end (epoch-ms, inclusive).

    Returns:
        Slim GeoJSON Features (``event`` / ``severity`` / ``headline`` /
        ``areaDesc`` plus ``id``, ``start_ms`` and ``end_ms`` — the interval
        the alert is drawn over, already capped by an early removal). Empty
        when the store does not exist yet.
    """
    path = store_path(layer_id)
    if not path.exists():
        return []
    with _connect(path, readonly=True) as conn:
        rows = conn.execute(
            'SELECT id, start_ms, MIN(end_ms, COALESCE(removed_ms, end_ms)), feature '
            'FROM alerts '
            'WHERE has_geometry = 1 AND start_ms <= ? '
            'AND MIN(end_ms, COALESCE(removed_ms, end_ms)) >= ? '
            'ORDER BY start_ms, id',
            (end_ms, start_ms),
        ).fetchall()
    return [_slim(json.loads(row[3]), row[0], row[1], row[2]) for row in rows]


def summary(layer_id: str) -> StoreSummary:
    """Summarize a layer's alert history (zeros / None when never ingested)."""
    path = store_path(layer_id)
    if not path.exists():
        return StoreSummary(0, 0, None, None)
    with _connect(path, readonly=True) as conn:
        count, with_geometry, oldest = conn.execute(
            'SELECT COUNT(*), COALESCE(SUM(has_geometry), 0), MIN(start_ms) FROM alerts'
        ).fetchone()
        return StoreSummary(count, with_geometry, oldest, _state(conn, _LAST_INGEST))
