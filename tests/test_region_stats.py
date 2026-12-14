"""Tests for the area-statistics region tier (``regions`` / ``region_stats`` / ``town_regions``).

Covers the schema the sidecar init creates, the ``region_id`` key builder
shared by the importer and the reads, and the parent-chain walk — including
the inverted borough-inside-a-city order and the bad-import guards.
"""

from __future__ import annotations

import sqlite3

import pytest

from api.db import REGION_CHAIN_MAX, US_REGION_ID, get_connection, region_chain, region_id


def _add_region(
    conn: sqlite3.Connection,
    rid: str,
    kind: str,
    name: str,
    parent: str | None,
    metro: str | None = None,
) -> None:
    """Insert one ``regions`` row."""
    conn.execute(
        'INSERT INTO places_db.regions (region_id, kind, name, parent_id, metro_id) '
        'VALUES (?, ?, ?, ?, ?)',
        (rid, kind, name, parent, metro),
    )


def test_region_id_carries_the_kind():
    # A county FIPS and a metro code are both five digits — the kind disambiguates.
    assert region_id('county', '08065') == 'county:08065'
    assert region_id('metro', '08065') == 'metro:08065'
    assert region_id('place', ' 0803455 ') == 'place:0803455'


def test_region_id_root_ignores_code():
    assert region_id('us') == US_REGION_ID
    assert region_id('us', '00') == US_REGION_ID


def test_region_id_rejects_unknown_kind_and_missing_code():
    assert region_id('cousub', '3402320230') == 'cousub:3402320230'
    with pytest.raises(ValueError):
        region_id('tract', '08065000100')
    with pytest.raises(ValueError):
        region_id('county')


def test_sidecar_init_creates_region_tables(client):
    conn = get_connection()
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM places_db.sqlite_master WHERE type = 'table'")
    }
    assert {'regions', 'region_stats', 'town_regions'} <= tables


def test_region_stats_one_value_per_region_metric_source(client):
    conn = get_connection()
    insert = (
        'INSERT INTO places_db.region_stats '
        '(region_id, metric, source, value, period, synced_at) VALUES (?, ?, ?, ?, ?, ?)'
    )
    conn.execute(insert, ('place:0803455', 'home_value', 'zillow', 410000, '2026-10', 'T'))
    conn.execute(insert, ('place:0803455', 'home_value', 'acs', 365000, '2020-2024', 'T'))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, ('place:0803455', 'home_value', 'acs', 1, '2020-2024', 'T'))


def test_region_chain_walks_to_the_root(client):
    conn = get_connection()
    _add_region(conn, 'us', 'us', 'United States', None)
    _add_region(conn, 'state:08', 'state', 'Colorado', 'us')
    _add_region(conn, 'county:08065', 'county', 'Lake County', 'state:08')
    _add_region(conn, 'place:0844320', 'place', 'Leadville', 'county:08065')
    chain = region_chain(conn, 'place:0844320')
    assert [r['kind'] for r in chain] == ['place', 'county', 'state', 'us']
    assert chain[0]['name'] == 'Leadville'


def test_region_chain_follows_links_not_a_fixed_level_order(client):
    # A New York borough is a county whose parent is a place; the metro spans
    # three states, so it rides as a side link and never enters the chain.
    conn = get_connection()
    _add_region(conn, 'us', 'us', 'United States', None)
    _add_region(conn, 'state:36', 'state', 'New York', 'us')
    _add_region(conn, 'metro:35620', 'metro', 'New York metro', 'us')
    _add_region(conn, 'place:3651000', 'place', 'New York', 'state:36', 'metro:35620')
    _add_region(conn, 'county:36047', 'county', 'Kings County', 'place:3651000', 'metro:35620')
    chain = region_chain(conn, 'county:36047')
    assert [r['kind'] for r in chain] == ['county', 'place', 'state', 'us']
    assert chain[0]['metro_id'] == 'metro:35620'


def test_region_chain_unknown_start_is_empty(client):
    assert region_chain(get_connection(), 'place:nope') == []


def test_region_chain_stops_at_a_dangling_parent(client):
    conn = get_connection()
    _add_region(conn, 'place:1', 'place', 'Orphan', 'county:missing')
    assert [r['region_id'] for r in region_chain(conn, 'place:1')] == ['place:1']


def test_region_chain_is_bounded_on_a_cycle(client):
    conn = get_connection()
    _add_region(conn, 'place:a', 'place', 'A', 'place:b')
    _add_region(conn, 'place:b', 'place', 'B', 'place:a')
    assert len(region_chain(conn, 'place:a')) == REGION_CHAIN_MAX
