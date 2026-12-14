"""Flask-client tests for ``GET /api/places/<id>/stats`` (the Drive HUD's town readout).

Seeds GeoNames settlements through the places importer and the region tier
through the town-stats importer's own :func:`write`, then checks the headline
fallback walk, source preference, and the layer list with its metro.
"""

from __future__ import annotations

from api.db import REGION_METRIC_SOURCES, get_connection
from tools.import_fbi_crime import OFFENSE_METRICS
from tools.import_places import GEONAMES_KIND_RANKS, GNIS_KIND_RANKS, Place, load
from tools.import_town_stats import (
    METRIC_HOME_VALUE,
    METRIC_INCOME,
    METRIC_STUDENTS,
    Build,
    lodging_metric,
    write,
)


def _settlement(source_id: str, name: str) -> Place:
    """A minimal GeoNames settlement row."""
    return Place(
        'populated_place', source_id, None, name, 39.25, -106.29, None, {}, population=2600
    )


def _seed() -> dict[str, int]:
    """Seed three settlements and a small region tier; return name → place id."""
    conn = get_connection()
    load(
        conn,
        [
            _settlement('1', 'Leadville'),
            _settlement('2', 'Twin Lakes'),
            _settlement('3', 'Unlinked'),
        ],
        [],
        source='geonames',
        kind_ranks=GEONAMES_KIND_RANKS,
    )
    load(
        conn,
        [Place('populated_place', '9', None, 'Hamlet', 39.0, -106.0, None, {})],
        [],
        source='gnis',
        kind_ranks=GNIS_KIND_RANKS,
    )
    write(
        conn,
        Build(
            regions=[
                ('us', 'us', 'United States', None, None),
                ('state:08', 'state', 'Colorado', 'us', None),
                ('metro:14720', 'metro', 'Breckenridge, CO', 'us', None),
                ('county:08065', 'county', 'Lake County', 'state:08', 'metro:14720'),
                ('place:0844320', 'place', 'Leadville', 'county:08065', None),
            ],
            stats=[
                ('place:0844320', 'home_value', 'zillow', 497000.0, '2026-10'),
                ('place:0844320', 'home_value', 'acs', 447000.0, '2020-2024'),
                ('county:08065', 'income', 'acs', 96000.0, '2020-2024'),
                ('county:08065', 'home_value', 'acs', 466000.0, '2020-2024'),
                ('metro:14720', 'income', 'acs', 101000.0, '2020-2024'),
                ('state:08', 'income', 'acs', 95000.0, '2020-2024'),
                ('us', 'income', 'acs', 80000.0, '2020-2024'),
            ],
            town_regions=[('1', 'place:0844320'), ('2', 'county:08065')],
        ),
    )
    ids = {row['name']: row['id'] for row in conn.execute('SELECT id, name FROM places').fetchall()}
    conn.close()
    return ids


def test_importer_metrics_are_the_ones_the_read_knows():
    written = {
        METRIC_INCOME,
        METRIC_HOME_VALUE,
        METRIC_STUDENTS,
        *OFFENSE_METRICS.values(),
        *(lodging_metric(month) for month in range(1, 13)),
    }
    assert written == set(REGION_METRIC_SOURCES)


def test_headline_prefers_zillow_and_walks_up_for_a_missing_metric(client):
    ids = _seed()
    body = client.get(f'/api/places/{ids["Leadville"]}/stats').get_json()
    home, income = body['stats']['home_value'], body['stats']['income']
    assert (home['value'], home['source'], home['kind'], home['name']) == (
        497000.0,
        'zillow',
        'place',
        'Leadville',
    )
    # No income at the place: the county's figure, named as such.
    assert (income['value'], income['kind'], income['name'], income['period']) == (
        96000.0,
        'county',
        'Lake County',
        '2020-2024',
    )
    assert body['synced_at']


def test_layers_list_the_chain_with_the_metro_ahead_of_the_state(client):
    ids = _seed()
    layers = client.get(f'/api/places/{ids["Leadville"]}/stats').get_json()['layers']
    assert [layer['kind'] for layer in layers] == ['place', 'county', 'metro', 'state', 'us']
    assert layers[2]['name'] == 'Breckenridge, CO'
    assert layers[2]['stats']['income']['value'] == 101000.0
    # Each layer carries its own values only — the place has no income of its own.
    assert set(layers[0]['stats']) == {'home_value'}
    assert layers[1]['stats']['home_value']['source'] == 'acs'


def test_metro_is_never_the_headline_fallback(client):
    # Twin Lakes starts at the county; the metro's income must not outrank it.
    ids = _seed()
    body = client.get(f'/api/places/{ids["Twin Lakes"]}/stats').get_json()
    assert body['stats']['income']['kind'] == 'county'
    assert body['stats']['home_value']['kind'] == 'county'
    assert [layer['kind'] for layer in body['layers']] == ['county', 'metro', 'state', 'us']


def test_unlinked_and_non_geonames_places_answer_empty(client):
    ids = _seed()
    for name in ('Unlinked', 'Hamlet'):
        body = client.get(f'/api/places/{ids[name]}/stats').get_json()
        assert body['stats'] == {} and body['layers'] == [] and body['synced_at'] is None


def test_unknown_place_is_404(client):
    assert client.get('/api/places/999999/stats').status_code == 404


def test_history_carries_the_headline_regions_series_and_the_nations(client):
    ids = _seed()
    conn = get_connection()
    conn.executemany(
        'INSERT INTO places_db.region_stats (region_id, metric, source, value, period, synced_at) '
        "VALUES (?, 'violent_crime', 'fbi', ?, '2023-2025', 'T')",
        [('county:08065', 180.0), ('us', 360.0)],
    )
    conn.executemany(
        'INSERT INTO places_db.region_series (region_id, metric, source, period, value) '
        "VALUES (?, 'violent_crime', 'fbi', ?, ?)",
        [
            ('county:08065', '2024', 170.0),
            ('county:08065', '2000', 210.0),
            ('us', '2000', 506.0),
            ('us', '2024', 363.0),
            ('state:08', '2024', 999.0),
        ],
    )
    conn.commit()
    conn.close()
    body = client.get(f'/api/places/{ids["Leadville"]}/stats').get_json()
    # Leadville has no crime figure of its own: the county's, with the county's trail.
    assert body['stats']['violent_crime']['kind'] == 'county'
    assert body['history'] == {
        'violent_crime': {
            'region_id': 'county:08065',
            'points': [['2000', 210.0], ['2024', 170.0]],
            'us': [['2000', 506.0], ['2024', 363.0]],
        }
    }
