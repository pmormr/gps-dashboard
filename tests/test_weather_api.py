"""Flask-client tests for the weather delivery routes.

Exercises the frame index (windowing, ordering, empty archive) and the per-frame
PMTiles route (existence + layer gating + byte-range support), plus the ``/data``
chunk surfacing the radar archive.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from PIL import Image

from weather import alerts, archive
from weather.registry import RADAR, RASTER_LAYERS, WARNINGS


@pytest.fixture
def wclient(tmp_path, monkeypatch):
    """The real app wired to a temp DB and a temp weather archive dir."""
    import api.db as db

    monkeypatch.setattr(db, 'DB_PATH', tmp_path / 'test.db')
    monkeypatch.setenv('GPS_WEATHER_ARCHIVE_DIR', str(tmp_path / 'weather'))
    from api.app import create_app

    app = create_app()
    app.config.update(TESTING=True)
    return app.test_client()


def _iso(frame_ms: int) -> str:
    """Format an epoch-ms frame key as the ISO-8601 the API takes."""
    return datetime.fromtimestamp(frame_ms / 1000, tz=UTC).isoformat().replace('+00:00', 'Z')


def _stage_frame(frame_ms: int) -> None:
    """Write a minimal real per-frame PMTiles archive for the radar layer."""
    tile = Image.new('RGBA', (256, 256), (255, 0, 0, 255))
    archive.pack_frame(RADAR, frame_ms, [(8, 40, 90, tile)])


def test_layers_lists_the_registry(wclient):
    _stage_frame(1000)
    _stage_frame(3000)
    body = wclient.get('/api/weather/layers').get_json()
    by_id = {entry['id']: entry for entry in body['layers']}
    assert list(by_id) == [*RASTER_LAYERS, 'warnings']
    radar = by_id['radar']
    assert radar['kind'] == 'raster'
    assert radar['cadence_ms'] == archive.duration_ms(RADAR.cadence)
    assert radar['max_age_ms'] == archive.duration_ms(RADAR.max_age)
    assert radar['retention_ms'] == 30 * 86_400_000
    assert radar['bounds'] == [-126.3, 24.9, -66.9, 49.4]
    assert (radar['min_zoom'], radar['max_zoom']) == (2, 8)
    assert radar['encoding'] == 'color'
    assert radar['scale'] is None
    assert radar['frames'] == {'count': 2, 'oldest': 1000, 'newest': 3000}
    assert by_id['warnings']['kind'] == 'vector'
    assert by_id['warnings']['history_ms'] == 30 * 86_400_000


def test_layers_serves_a_server_colored_legend(wclient):
    layers = wclient.get('/api/weather/layers').get_json()['layers']
    rain = next(entry for entry in layers if entry['id'] == 'rain_24h')
    assert rain['encoding'] == 'color'
    assert len(rain['legend']) == 24
    assert rain['legend'][0] == {'label': '0.01″', 'color': '#00ecec'}
    assert rain['legend'][-1] == {'label': '24″', 'color': '#ffffc0'}


def test_value_reads_a_point_from_a_temperature_frame(wclient):
    from weather.registry import TEMP

    tile = Image.new('P', (256, 256), 93)  # index 93 = 32 °F
    tile.putpalette([0, 0, 0] * 256)
    archive.pack_frame(TEMP, 5000, [(6, 13, 24, tile)])  # the z6 tile over Colorado
    body = wclient.get('/api/weather/temp/value?lat=39.74&lon=-104.99&frame=5000').get_json()
    assert body == {
        'layer': 'temp',
        'frame': 5000,
        'lat': 39.74,
        'lon': -104.99,
        'value': 32.0,
        'unit': '°F',
    }
    off = wclient.get('/api/weather/temp/value?lat=25.0&lon=-80.0&frame=5000').get_json()
    assert off['value'] is None


def test_value_errors(wclient):
    assert wclient.get('/api/weather/radar/value?lat=1&lon=1&frame=1').status_code == 404
    assert wclient.get('/api/weather/temp/value?lat=39&lon=-105').status_code == 400
    assert wclient.get('/api/weather/temp/value?lat=95&lon=-105&frame=1').status_code == 400
    assert wclient.get('/api/weather/temp/value?lat=39&lon=-105&frame=777').status_code == 404


def test_layers_empty_archive_has_null_span(wclient):
    layers = wclient.get('/api/weather/layers').get_json()['layers']
    radar = next(entry for entry in layers if entry['id'] == 'radar')
    assert radar['frames'] == {'count': 0, 'oldest': None, 'newest': None}


def test_layers_describes_a_value_scale(wclient, monkeypatch):
    from dataclasses import replace

    from weather import registry
    from weather.registry import ValueScale

    scale = ValueScale(unit='°F', offset=61, stops=((-60.0, (145, 60, 160)), (194.0, (60, 0, 40))))
    monkeypatch.setitem(registry.RASTER_LAYERS, 'radar', replace(RADAR, scale=scale))
    layers = wclient.get('/api/weather/layers').get_json()['layers']
    radar = next(entry for entry in layers if entry['id'] == 'radar')
    assert radar['encoding'] == 'value'
    assert radar['scale'] == {
        'unit': '°F',
        'offset': 61,
        'stops': [[-60.0, '#913ca0'], [194.0, '#3c0028']],
    }


def test_frames_empty_archive(wclient):
    resp = wclient.get('/api/weather/radar/frames')
    assert resp.status_code == 200
    body = resp.get_json()
    assert body == {
        'layer': 'radar',
        'generated_at': body['generated_at'],
        'count': 0,
        'newest': None,
        'oldest': None,
        'frames': [],
    }


def test_frames_lists_newest_first(wclient):
    for ts in (1000, 3000, 2000):
        _stage_frame(ts)
    body = wclient.get('/api/weather/radar/frames').get_json()
    assert body['frames'] == [3000, 2000, 1000]
    assert body['count'] == 3
    assert body['newest'] == 3000
    assert body['oldest'] == 1000


def test_frames_window_trims_to_recent(wclient):
    import time

    now_ms = int(time.time() * 1000)
    recent = now_ms - 30 * 60_000  # 30 min ago
    old = now_ms - 5 * 3_600_000  # 5 h ago
    _stage_frame(recent)
    _stage_frame(old)
    body = wclient.get('/api/weather/radar/frames?window=1').get_json()
    assert body['frames'] == [recent]


def test_frames_explicit_span_is_inclusive(wclient):
    base = 1_798_000_000_000
    for offset in (0, 60_000, 120_000, 180_000):
        _stage_frame(base + offset)
    body = wclient.get(
        f'/api/weather/radar/frames?start={_iso(base + 60_000)}&end={_iso(base + 120_000)}'
    ).get_json()
    assert body['frames'] == [base + 120_000, base + 60_000]
    assert body['newest'] == base + 120_000
    assert body['oldest'] == base + 60_000


def test_frames_span_bounds_are_independent(wclient):
    base = 1_798_000_000_000
    for offset in (0, 60_000, 120_000):
        _stage_frame(base + offset)
    after = wclient.get(f'/api/weather/radar/frames?start={_iso(base + 60_000)}').get_json()
    assert after['frames'] == [base + 120_000, base + 60_000]
    before = wclient.get(f'/api/weather/radar/frames?end={_iso(base + 60_000)}').get_json()
    assert before['frames'] == [base + 60_000, base]


def test_frames_malformed_span_400(wclient):
    resp = wclient.get('/api/weather/radar/frames?start=yesterday')
    assert resp.status_code == 400
    assert 'start' in resp.get_json()['error']


def test_frames_unknown_layer_404(wclient):
    assert wclient.get('/api/weather/nope/frames').status_code == 404


def test_pmtiles_missing_frame_404(wclient):
    assert wclient.get('/tiles/weather/radar/123.pmtiles').status_code == 404


def test_pmtiles_unknown_layer_404(wclient):
    _stage_frame(123)
    assert wclient.get('/tiles/weather/nope/123.pmtiles').status_code == 404


def test_pmtiles_served_with_range_support(wclient):
    _stage_frame(1785267488000)
    resp = wclient.get('/tiles/weather/radar/1785267488000.pmtiles')
    assert resp.status_code == 200
    assert resp.headers['Accept-Ranges'] == 'bytes'
    assert resp.data[:7] == b'PMTiles'  # spec magic

    ranged = wclient.get(
        '/tiles/weather/radar/1785267488000.pmtiles', headers={'Range': 'bytes=0-6'}
    )
    assert ranged.status_code == 206
    assert ranged.data == b'PMTiles'


def test_geojson_empty_when_never_fetched(wclient):
    body = wclient.get('/api/weather/warnings/geojson').get_json()
    assert body == {'type': 'FeatureCollection', 'features': [], 'fetched_at': None}


def test_geojson_serves_snapshot_with_fetched_at(wclient, tmp_path):
    import httpx

    from weather import registry, vector
    from weather.registry import WARNINGS

    fc = {
        'type': 'FeatureCollection',
        'features': [{'type': 'Feature', 'geometry': None, 'properties': {}}],
    }
    client = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=fc)))
    vector.fetch_and_store(WARNINGS, client=client)
    assert registry.vector_path('warnings').exists()

    body = wclient.get('/api/weather/warnings/geojson').get_json()
    assert body['type'] == 'FeatureCollection'
    assert len(body['features']) == 1
    assert body['fetched_at'] is not None  # file mtime, canonical ms-UTC


def test_geojson_unknown_layer_404(wclient):
    assert wclient.get('/api/weather/radar/geojson').status_code == 404


def _stage_alert(alert_id: str, sent_ms: int, expires_ms: int, now_ms: int) -> None:
    """Fold a one-polygon active feed into the warnings history."""
    feature = {
        'type': 'Feature',
        'geometry': {'type': 'Polygon', 'coordinates': [[[0, 0], [1, 0], [1, 1], [0, 0]]]},
        'properties': {
            'id': alert_id,
            'sent': _iso(sent_ms),
            'expires': _iso(expires_ms),
            'event': 'Flood Warning',
            'severity': 'Severe',
        },
    }
    alerts.ingest(WARNINGS, {'type': 'FeatureCollection', 'features': [feature]}, now_ms)


def test_history_returns_alerts_overlapping_the_span(wclient):
    hour = 3_600_000
    _stage_alert('a', 10 * hour, 12 * hour, 10 * hour)
    url = '/api/weather/warnings/history?start={}&end={}'
    body = wclient.get(url.format(_iso(11 * hour), _iso(15 * hour))).get_json()
    assert body['type'] == 'FeatureCollection'
    assert body['fetched_at'] is not None
    (feature,) = body['features']
    assert feature['properties']['id'] == 'a'
    assert feature['properties']['start_ms'] == 10 * hour
    assert feature['properties']['end_ms'] == 12 * hour
    assert wclient.get(url.format(_iso(13 * hour), _iso(15 * hour))).get_json()['features'] == []


def test_history_before_any_fetch_is_empty(wclient):
    resp = wclient.get(f'/api/weather/warnings/history?start={_iso(0)}&end={_iso(1000)}')
    assert resp.get_json() == {'type': 'FeatureCollection', 'features': [], 'fetched_at': None}


def test_history_requires_both_bounds(wclient):
    assert wclient.get(f'/api/weather/warnings/history?start={_iso(0)}').status_code == 400
    assert wclient.get('/api/weather/warnings/history?start=nope&end=nope').status_code == 400


def test_history_unknown_layer_404(wclient):
    resp = wclient.get(f'/api/weather/radar/history?start={_iso(0)}&end={_iso(1)}')
    assert resp.status_code == 404


def test_data_status_includes_warnings_history_chunk(wclient):
    _stage_alert('a', 1000, 2000, 1500)
    chunks = wclient.get('/api/data/status').get_json()['chunks']
    history = next(c for c in chunks if c['id'] == 'weather_warnings')
    assert history['action'] == 'readonly'
    assert history['detail'] == {'alerts': 1, 'polygons': 1, 'span_days': 0.0}


def test_data_status_includes_radar_chunk(wclient):
    _stage_frame(1000)
    _stage_frame(2000)
    chunks = wclient.get('/api/data/status').get_json()['chunks']
    radar = next(c for c in chunks if c['id'] == 'weather_radar')
    assert radar['section'] == 'map'
    assert radar['action'] == 'readonly'
    assert radar['state'] == 'ok'
    assert radar['detail']['frames'] == 2
