"""Tests for forecast issuances: the reader, the capture loop, the bookkeeping.

A forecast layer is "the latest issuance", not a rolling archive — these pin
what that means on disk: every frame rewritten, stale future frames dropped,
the recent past kept for its retention, and no download unless the upstream
file changed and a check is due.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from grib_encoder import NX, NY, REFERENCE, complex_packed, grib_message, simple_packed

from tools import fetch_weather
from weather import archive, drivers, grib, valuetiles
from weather.grib import IndexedField
from weather.lambert import LambertProjection
from weather.registry import RADAR, TEMP_FCST, GribIssuance
from weather.source import SourceError

HOUR = 3_600_000
T0 = round(REFERENCE.timestamp() * 1000)

#: The forecast layer over the synthetic grid's corner of the map.
LAYER = replace(TEMP_FCST, lon_bounds=(-128.0, -125.0), lat_bounds=(18.0, 21.0))


def _kelvin(value: int) -> list[int]:
    return [value * 100] * (NX * NY)


def _issuance(*leads_and_kelvin: tuple[int, int]) -> bytes:
    """A forecast file: one message per (lead hours, kelvin), WMO junk between."""
    parts = [
        b'****0000001234****\nLAUZ98 KWBN 231800\n'
        + grib_message(complex_packed(list(_kelvin(k)), d=2, missing=False), lead=lead)
        for lead, k in leads_and_kelvin
    ]
    return b''.join(parts)


class FakeIssuance:
    """An issuance reader serving canned fields."""

    def __init__(self, modified: str, body: bytes, *, fail_after: int | None = None) -> None:
        self.modified = modified
        self.body = body
        self.fail_after = fail_after
        self.up = True
        self.checks = 0
        self.downloads = 0

    def last_modified(self) -> str:
        self.checks += 1
        if not self.up:
            raise SourceError('no route')
        return self.modified

    def fields(self) -> Iterator[IndexedField]:
        self.downloads += 1
        for n, message in enumerate(grib.iter_messages(self.body)):
            if self.fail_after is not None and n >= self.fail_after:
                raise SourceError('truncated download')
            yield grib.decode_indexed(message, lambda kelvin: round(kelvin) - 200)

    def close(self) -> None:
        raise AssertionError("an injected reader is the caller's to close")


@pytest.fixture(autouse=True)
def archive_root(tmp_path, monkeypatch):
    monkeypatch.setenv('GPS_WEATHER_ARCHIVE_DIR', str(tmp_path))
    return tmp_path


def test_select_superseded_drops_stale_future_frames_only():
    on_disk = [1, 2, 3, 4, 5, 6]
    assert archive.select_superseded(on_disk, [3, 5, 6, 9]) == [4]
    assert archive.select_superseded(on_disk, []) == []


def test_first_issuance_writes_a_frame_per_valid_time():
    reader = FakeIssuance('mod-1', _issuance((1, 280), (2, 281), (5, 282)))
    assert fetch_weather.fetch_issuance(LAYER, source=reader, now_ms=T0) == 3
    assert archive.existing_frames(LAYER.id) == {T0 + HOUR, T0 + 2 * HOUR, T0 + 5 * HOUR}
    state = archive.read_issuance_state(LAYER.id)
    assert state == {
        'checked_ms': T0,
        'last_modified': 'mod-1',
        'reference_ms': T0,
        'frames': 3,
    }


def test_no_check_until_the_poll_interval_has_passed():
    reader = FakeIssuance('mod-1', _issuance((1, 280)))
    fetch_weather.fetch_issuance(LAYER, source=reader, now_ms=T0)
    assert fetch_weather.fetch_issuance(LAYER, source=reader, now_ms=T0 + 2 * HOUR) == 0
    assert reader.checks == 1


def test_unchanged_issuance_is_not_downloaded_again():
    reader = FakeIssuance('mod-1', _issuance((1, 280)))
    fetch_weather.fetch_issuance(LAYER, source=reader, now_ms=T0)
    assert fetch_weather.fetch_issuance(LAYER, source=reader, now_ms=T0 + 3 * HOUR) == 0
    assert (reader.checks, reader.downloads) == (2, 1)
    assert archive.read_issuance_state(LAYER.id)['checked_ms'] == T0 + 3 * HOUR


def test_force_checks_now_and_rewrites():
    reader = FakeIssuance('mod-1', _issuance((1, 280)))
    fetch_weather.fetch_issuance(LAYER, source=reader, now_ms=T0)
    assert fetch_weather.fetch_issuance(LAYER, source=reader, now_ms=T0 + 1, force=True) == 1
    assert reader.downloads == 2


def test_new_issuance_replaces_drops_and_keeps_the_recent_past():
    first = FakeIssuance('mod-1', _issuance((1, 280), (2, 281), (4, 282), (5, 283)))
    fetch_weather.fetch_issuance(LAYER, source=first, now_ms=T0)
    before = archive.frame_span(LAYER.id)
    # Three hours on: the new file starts at +4 h and no longer has +5 h.
    second = FakeIssuance('mod-2', _issuance((4, 290), (6, 291)))
    assert fetch_weather.fetch_issuance(LAYER, source=second, now_ms=T0 + 3 * HOUR) == 2
    assert archive.existing_frames(LAYER.id) == {
        T0 + HOUR,  # the earlier issuance's recent past, inside retention
        T0 + 2 * HOUR,
        T0 + 4 * HOUR,  # rewritten
        T0 + 6 * HOUR,  # new
    }
    assert before == (4, T0 + HOUR, T0 + 5 * HOUR)


def test_a_valid_time_carried_twice_keeps_the_first():
    """Two files of one issuance may overlap: the first listed owns the frame."""
    reader = FakeIssuance('mod-1', _issuance((1, 280), (2, 281), (2, 290)))
    assert fetch_weather.fetch_issuance(LAYER, source=reader, now_ms=T0) == 2
    assert archive.existing_frames(LAYER.id) == {T0 + HOUR, T0 + 2 * HOUR}
    grid = next(reader.fields()).grid
    lon, lat = LambertProjection(grid).lonlat(NX // 2, NY // 2)
    scale = LAYER.scale
    assert scale is not None
    assert valuetiles.value_at(LAYER, T0 + 2 * HOUR, lon, lat) == (281 - 200) - scale.offset


def test_frames_past_retention_are_pruned():
    assert LAYER.retention == timedelta(hours=6)
    first = FakeIssuance('mod-1', _issuance((1, 280), (2, 281)))
    fetch_weather.fetch_issuance(LAYER, source=first, now_ms=T0)
    later = T0 + 7 * HOUR + 1  # +1 h is now >6 h past valid; +2 h is not
    second = FakeIssuance('mod-2', _issuance((9, 290)))
    fetch_weather.fetch_issuance(LAYER, source=second, now_ms=later)
    assert archive.existing_frames(LAYER.id) == {T0 + 2 * HOUR, T0 + 9 * HOUR}


def test_unreachable_is_a_noop_that_does_not_count_as_a_check():
    reader = FakeIssuance('mod-1', _issuance((1, 280)))
    reader.up = False
    assert fetch_weather.fetch_issuance(LAYER, source=reader, now_ms=T0) == 0
    assert archive.read_issuance_state(LAYER.id) == {}
    reader.up = True
    assert fetch_weather.fetch_issuance(LAYER, source=reader, now_ms=T0 + 1) == 1


def test_failed_download_counts_as_a_check_but_not_as_the_issuance():
    """A bad file costs one download per poll interval, not one per tick."""
    reader = FakeIssuance('mod-1', _issuance((1, 280), (2, 281)), fail_after=1)
    assert fetch_weather.fetch_issuance(LAYER, source=reader, now_ms=T0) == 1
    state = archive.read_issuance_state(LAYER.id)
    assert state == {'checked_ms': T0}
    assert fetch_weather.fetch_issuance(LAYER, source=reader, now_ms=T0 + HOUR) == 0
    assert reader.downloads == 1
    reader.fail_after = None
    assert fetch_weather.fetch_issuance(LAYER, source=reader, now_ms=T0 + 3 * HOUR) == 2


def test_fetch_issuance_rejects_other_sources():
    with pytest.raises(TypeError, match='not an issuance layer'):
        fetch_weather.fetch_issuance(RADAR)


def _reader(handler) -> drivers.IssuanceSource:
    assert isinstance(LAYER.source, GribIssuance)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return drivers.IssuanceSource(LAYER, LAYER.source, client=client)


def _one_file_reader(handler) -> drivers.IssuanceSource:
    """A reader over the issuance's first file alone."""
    assert isinstance(LAYER.source, GribIssuance)
    source = replace(LAYER.source, urls=LAYER.source.urls[:1])
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return drivers.IssuanceSource(LAYER, source, client=client)


def test_reader_joins_every_files_last_modified_from_heads():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        stamp = 'near' if 'VP.001-003' in request.url.path else 'far'
        return httpx.Response(200, headers={'last-modified': stamp})

    assert _reader(handler).last_modified() == 'near | far'
    assert [r.method for r in seen] == ['HEAD', 'HEAD']
    assert 'github.com' in seen[0].headers['User-Agent']


def test_reader_needs_every_file_to_answer_the_check():
    def handler(request: httpx.Request) -> httpx.Response:
        if 'VP.004-007' in request.url.path:
            return httpx.Response(503)
        return httpx.Response(200, headers={'last-modified': 'near'})

    with pytest.raises(SourceError, match='check failed'):
        _reader(handler).last_modified()


def test_reader_last_modified_failures_are_source_errors():
    with pytest.raises(SourceError, match='check failed'):
        _reader(lambda request: httpx.Response(503)).last_modified()
    with pytest.raises(SourceError, match='no Last-Modified'):
        _reader(lambda request: httpx.Response(200)).last_modified()


def test_reader_decodes_every_message_to_the_layer_scale():
    body = _issuance((1, 280), (3, 300))
    reader = _one_file_reader(lambda request: httpx.Response(200, content=body))
    fields = list(reader.fields())
    assert [f.forecast for f in fields] == [timedelta(hours=1), timedelta(hours=3)]
    assert set(fields[0].data) == {44 + 61}  # 280 K = 44.3 °F
    assert set(fields[1].data) == {80 + 61}  # 300 K = 80.3 °F


def test_reader_reads_the_files_in_listed_order():
    def handler(request: httpx.Request) -> httpx.Response:
        near = 'VP.001-003' in request.url.path
        body = _issuance((1, 280), (3, 281)) if near else _issuance((78, 282))
        return httpx.Response(200, content=body)

    fields = list(_reader(handler).fields())
    assert [f.forecast for f in fields] == [
        timedelta(hours=1),
        timedelta(hours=3),
        timedelta(hours=78),
    ]


def test_reader_wraps_download_and_decode_failures():
    with pytest.raises(SourceError, match='download failed'):
        list(_reader(lambda request: httpx.Response(500)).fields())
    bad = grib_message(simple_packed([1] * (NX * NY), 8), bitmap=0)
    with pytest.raises(SourceError, match='decode failed'):
        list(_reader(lambda request: httpx.Response(200, content=bad)).fields())


def test_the_forecast_layer_reads_both_ndfd_files_nearest_first():
    assert isinstance(TEMP_FCST.source, GribIssuance)
    assert [url.rsplit('/', 2)[-2] for url in TEMP_FCST.source.urls] == [
        'VP.001-003',
        'VP.004-007',
    ]


def test_open_issuance_and_open_driver_keep_to_their_kinds():
    reader = drivers.open_issuance(TEMP_FCST)
    reader.close()
    with pytest.raises(TypeError, match='not an issuance layer'):
        drivers.open_issuance(RADAR)
    with pytest.raises(TypeError, match='no driver'):
        drivers.open_driver(TEMP_FCST)
