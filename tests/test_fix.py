"""Latest-fix snapshot tests — fresh, stale, absent, and partially-populated fixes."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from api.db import init_db, now_canonical
from common.fix import NO_FIX, FixSnap, snap_latest_fix


@pytest.fixture
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sqlite3.Connection]:
    """An initialised throwaway DB connection (places sidecar rides beside it)."""
    import api.db as db

    monkeypatch.setattr(db, 'DB_PATH', tmp_path / 'test.db')
    c = db.get_connection()
    init_db(c)
    yield c
    c.close()


def _insert(conn: sqlite3.Connection, timestamp: str, **cols: float | None) -> None:
    """Insert one raw fix at 39.7, -105.2 with any extra columns given."""
    names = ['timestamp', 'lat', 'lon', 'mode', *cols]
    values = [timestamp, 39.7, -105.2, 3, *cols.values()]
    conn.execute(
        f'INSERT INTO gps_points ({", ".join(names)}) VALUES ({", ".join("?" * len(names))})',
        values,
    )


def test_fresh_fix_carries_position_and_motion(conn: sqlite3.Connection) -> None:
    _insert(conn, now_canonical(), track=271.5, speed=24.6)
    assert snap_latest_fix(conn) == FixSnap(lat=39.7, lon=-105.2, heading=271.5, speed=24.6)


def test_missing_motion_columns_are_none(conn: sqlite3.Connection) -> None:
    _insert(conn, now_canonical())
    assert snap_latest_fix(conn) == FixSnap(lat=39.7, lon=-105.2, heading=None, speed=None)


def test_stale_fix_is_no_fix(conn: sqlite3.Connection) -> None:
    _insert(conn, '2020-01-01T00:00:00.000Z', track=90.0, speed=1.0)
    assert snap_latest_fix(conn) == NO_FIX


def test_max_age_is_overridable(conn: sqlite3.Connection) -> None:
    _insert(conn, '2020-01-01T00:00:00.000Z')
    assert snap_latest_fix(conn, max_age_s=float('inf')).lat == 39.7


def test_newest_row_wins(conn: sqlite3.Connection) -> None:
    _insert(conn, now_canonical(), speed=1.0)
    _insert(conn, now_canonical(), speed=2.0)
    assert snap_latest_fix(conn).speed == 2.0


def test_no_points_is_no_fix(conn: sqlite3.Connection) -> None:
    assert snap_latest_fix(conn) == NO_FIX
