"""Tests for the rolling alert history (``weather/alerts.py``).

The interval rules are pinned as a table; the store is driven through a
sequence of fetches of the active feed — an alert appearing, staying, leaving
early, ending on time, coming back — and read back by span.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from weather import alerts
from weather.archive import duration_ms
from weather.registry import WARNINGS

MIN = 60_000
T0 = 1_800_000_000_000

SQUARE = {'type': 'Polygon', 'coordinates': [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]}


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).isoformat()


def _alert(
    alert_id: str,
    sent_ms: int,
    expires_ms: int,
    *,
    ends_ms: int | None = None,
    geometry: dict[str, Any] | None = SQUARE,
    **props: Any,
) -> dict[str, Any]:
    return {
        'id': f'https://api.weather.gov/alerts/{alert_id}',
        'type': 'Feature',
        'geometry': geometry,
        'properties': {
            'id': alert_id,
            'sent': _iso(sent_ms),
            'onset': _iso(sent_ms + 60 * MIN),
            'expires': _iso(expires_ms),
            'ends': _iso(ends_ms) if ends_ms is not None else None,
            'event': 'Tornado Warning',
            'severity': 'Extreme',
            'headline': f'{alert_id} headline',
            'areaDesc': 'Somewhere',
            'description': 'long text ' * 50,
            **props,
        },
    }


def _feed(*features: dict[str, Any]) -> dict[str, Any]:
    return {'type': 'FeatureCollection', 'features': list(features)}


@pytest.fixture(autouse=True)
def archive_root(tmp_path, monkeypatch):
    monkeypatch.setenv('GPS_WEATHER_ARCHIVE_DIR', str(tmp_path))
    return tmp_path


def _ids(start_ms: int, end_ms: int) -> list[str]:
    return [f['properties']['id'] for f in alerts.query('warnings', start_ms, end_ms)]


def test_interval_starts_when_sent_not_at_onset():
    """An issued alert is on the map at once, whatever its onset."""
    assert alerts.feature_interval(_alert('a', T0, T0 + 30 * MIN)) == ('a', T0, T0 + 30 * MIN)


def test_interval_prefers_ends_over_expires():
    feature = _alert('a', T0, T0 + 30 * MIN, ends_ms=T0 + 300 * MIN)
    assert alerts.feature_interval(feature) == ('a', T0, T0 + 300 * MIN)


def test_interval_falls_back_through_the_start_fields():
    feature = _alert('a', T0, T0 + 30 * MIN, sent=None, effective=None)
    assert alerts.feature_interval(feature) == ('a', T0 + 60 * MIN, T0 + 30 * MIN)


@pytest.mark.parametrize(
    'feature',
    [
        {'type': 'Feature', 'geometry': None, 'properties': None},
        _alert('', T0, T0 + MIN) | {'id': None},
        _alert('a', T0, T0 + MIN, expires=None),
        _alert('a', T0, T0 + MIN, expires='soon'),
        _alert('a', T0, T0 + MIN, sent='2026-12-23T10:00:00', effective=None, onset=None),
    ],
)
def test_interval_none_when_unplaceable(feature):
    assert alerts.feature_interval(feature) is None


def test_query_before_any_ingest_is_empty():
    assert alerts.query('warnings', 0, T0) == []
    assert alerts.summary('warnings') == alerts.StoreSummary(0, 0, None, None)


def test_ingest_stores_and_query_returns_slim_features():
    result = alerts.ingest(WARNINGS, _feed(_alert('a', T0, T0 + 30 * MIN)), T0 + MIN)
    assert (result.seen, result.added, result.removed, result.pruned) == (1, 1, 0, 0)
    (feature,) = alerts.query('warnings', T0, T0 + 5 * MIN)
    assert feature['geometry'] == SQUARE
    assert feature['properties'] == {
        'id': 'a',
        'event': 'Tornado Warning',
        'severity': 'Extreme',
        'headline': 'a headline',
        'areaDesc': 'Somewhere',
        'start_ms': T0,
        'end_ms': T0 + 30 * MIN,
    }


def test_query_overlap_is_inclusive_at_both_edges():
    alerts.ingest(WARNINGS, _feed(_alert('a', T0, T0 + 30 * MIN)), T0 + MIN)
    assert _ids(T0 - 10 * MIN, T0) == ['a']
    assert _ids(T0 + 30 * MIN, T0 + 40 * MIN) == ['a']
    assert _ids(T0 - 10 * MIN, T0 - 1) == []
    assert _ids(T0 + 30 * MIN + 1, T0 + 40 * MIN) == []


def test_zone_only_alerts_are_kept_but_not_returned():
    feed = _feed(
        _alert('zone', T0, T0 + 30 * MIN, geometry=None), _alert('poly', T0, T0 + 30 * MIN)
    )
    alerts.ingest(WARNINGS, feed, T0 + MIN)
    assert _ids(T0, T0 + MIN) == ['poly']
    held = alerts.summary('warnings')
    assert (held.alerts, held.with_geometry) == (2, 1)
    assert held.oldest_ms == T0
    assert held.last_ingest_ms == T0 + MIN


def test_alert_leaving_the_feed_early_ends_at_the_last_fetch_that_saw_it():
    long_alert = _alert('a', T0, T0 + 600 * MIN)
    alerts.ingest(WARNINGS, _feed(long_alert), T0 + 5 * MIN)
    alerts.ingest(WARNINGS, _feed(long_alert), T0 + 10 * MIN)
    result = alerts.ingest(WARNINGS, _feed(), T0 + 15 * MIN)
    assert result.removed == 1
    (feature,) = alerts.query('warnings', T0, T0 + 600 * MIN)
    assert feature['properties']['end_ms'] == T0 + 10 * MIN
    assert _ids(T0 + 11 * MIN, T0 + 600 * MIN) == []


def test_alert_that_ran_its_course_keeps_its_own_end():
    alerts.ingest(WARNINGS, _feed(_alert('a', T0, T0 + 12 * MIN)), T0 + 10 * MIN)
    result = alerts.ingest(WARNINGS, _feed(), T0 + 15 * MIN)
    assert result.removed == 0
    (feature,) = alerts.query('warnings', T0, T0 + 600 * MIN)
    assert feature['properties']['end_ms'] == T0 + 12 * MIN


def test_alert_back_in_the_feed_loses_its_removal_stamp():
    long_alert = _alert('a', T0, T0 + 600 * MIN)
    alerts.ingest(WARNINGS, _feed(long_alert), T0 + 5 * MIN)
    alerts.ingest(WARNINGS, _feed(), T0 + 10 * MIN)
    alerts.ingest(WARNINGS, _feed(long_alert), T0 + 15 * MIN)
    (feature,) = alerts.query('warnings', T0, T0 + 600 * MIN)
    assert feature['properties']['end_ms'] == T0 + 600 * MIN


def test_reingesting_the_same_feed_adds_nothing():
    feed = _feed(_alert('a', T0, T0 + 600 * MIN), _alert('b', T0, T0 + 600 * MIN))
    alerts.ingest(WARNINGS, feed, T0 + 5 * MIN)
    result = alerts.ingest(WARNINGS, feed, T0 + 10 * MIN)
    assert (result.seen, result.added, result.removed) == (2, 0, 0)
    assert _ids(T0, T0 + MIN) == ['a', 'b']


def test_prune_drops_alerts_past_the_history_window():
    assert WARNINGS.history is not None
    alerts.ingest(WARNINGS, _feed(_alert('old', T0, T0 + 30 * MIN)), T0 + MIN)
    later = T0 + duration_ms(WARNINGS.history) + 31 * MIN
    result = alerts.ingest(WARNINGS, _feed(_alert('new', later - MIN, later + 30 * MIN)), later)
    assert result.pruned == 1
    assert _ids(0, later + 60 * MIN) == ['new']


def test_unplaceable_features_are_skipped():
    feed = _feed(
        _alert('a', T0, T0 + MIN, expires=None), 'not a feature', _alert('b', T0, T0 + MIN)
    )
    assert alerts.ingest(WARNINGS, feed, T0).seen == 1
