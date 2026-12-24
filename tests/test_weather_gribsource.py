"""Tests for the indexed-GRIB driver (RTMA temperature).

A MockTransport serves a tiny synthetic cycle — an ``.idx`` sidecar and a
file whose temperature message sits at a byte offset — so the enumerate →
index → ranged read → decode → pyramid path runs without the network.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from grib_encoder import NX, NY, REFERENCE, grib_message, simple_packed

from weather import drivers
from weather.registry import RADAR, TEMP, GribIndexed
from weather.source import NotPublished, SourceError

HOUR = 3_600_000
FRAME = round(REFERENCE.timestamp() * 1000)

#: 280 K everywhere, in hundredths (simple packing, D = 2).
MESSAGE = grib_message(simple_packed([28000] * (NX * NY), 16, d=2))
PADDING = b'x' * 37
FILE = PADDING + MESSAGE + b'trailing-message'
INDEX = (
    f'1:0:d=2026122318:HGT:surface:anl:\n'
    f'2:{len(PADDING)}:d=2026122318:TMP:2 m above ground:anl:\n'
    f'3:{len(PADDING) + len(MESSAGE)}:d=2026122318:DPT:2 m above ground:anl:\n'
)


def _driver(handler, *, now_ms: int = FRAME + 2 * HOUR) -> drivers.GribIndexedDriver:
    assert isinstance(TEMP.source, GribIndexed)
    return drivers.GribIndexedDriver(
        TEMP,
        TEMP.source,
        clock=lambda: now_ms,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def _serve(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith('.idx'):
        return httpx.Response(200, text=INDEX)
    first, _, last = request.headers['Range'].removeprefix('bytes=').partition('-')
    return httpx.Response(206, content=FILE[int(first) : int(last) + 1])


def test_frames_are_the_hours_inside_retention_newest_first():
    now = FRAME + 50 * 60_000  # 18:50 — the 18Z cycle is 50 min old, publishable
    frames = _driver(_serve, now_ms=now).list_frames()
    assert frames[0] == FRAME
    assert frames[1] == FRAME - HOUR
    assert all(a - b == HOUR for a, b in zip(frames, frames[1:], strict=False))
    assert frames[-1] >= now - round(TEMP.retention.total_seconds() * 1000)
    assert len(frames) == 30 * 24


def test_the_current_hour_waits_out_the_publish_lag():
    now = FRAME + 30 * 60_000  # 18:30 — the 18Z cycle is not out yet
    assert _driver(_serve, now_ms=now).list_frames()[0] == FRAME - HOUR


def test_render_reads_one_message_by_range_and_builds_value_tiles():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _serve(request)

    tiles = list(_driver(handler).render(FRAME))
    assert tiles
    assert {tile.mode for _z, _x, _y, tile in tiles} == {'P'}
    indices = set().union(*(set(tile.tobytes()) for _z, _x, _y, tile in tiles))
    assert indices <= {0, 44 + 61}  # 280 K = 44.3 °F -> index 44 + 61
    assert 44 + 61 in indices
    paths = [request.url.path for request in seen]
    assert paths[0] == '/rtma2p5.20261223/rtma2p5.t18z.2dvaranl_ndfd.grb2_wexp.idx'
    assert paths[1] == '/rtma2p5.20261223/rtma2p5.t18z.2dvaranl_ndfd.grb2_wexp'
    last = len(PADDING) + len(MESSAGE) - 1
    assert seen[1].headers['Range'] == f'bytes={len(PADDING)}-{last}'
    assert 'github.com' in seen[0].headers['User-Agent']


def test_unpublished_cycle_is_not_published():
    driver = _driver(lambda request: httpx.Response(404))
    with pytest.raises(NotPublished, match='not published'):
        driver.render(FRAME)


def test_cycle_without_the_field_is_a_source_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text='1:0:d=2026122318:HGT:surface:anl:\n')

    with pytest.raises(SourceError, match='no .* message'):
        _driver(handler).render(FRAME)


def test_a_cycle_for_another_hour_is_refused():
    with pytest.raises(SourceError, match='not the frame'):
        _driver(_serve).render(FRAME - HOUR)


def test_garbage_bytes_are_a_source_error_not_a_crash():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith('.idx'):
            return httpx.Response(200, text=INDEX)
        return httpx.Response(206, content=b'not a grib message at all')

    with pytest.raises(SourceError, match='decode failed'):
        _driver(handler).render(FRAME)


def test_server_error_is_a_source_error():
    with pytest.raises(SourceError, match='fetch failed'):
        _driver(lambda request: httpx.Response(503)).render(FRAME)


def test_reachable_reflects_the_bucket():
    assert _driver(lambda request: httpx.Response(200, text='<ListBucketResult/>')).reachable()
    assert not _driver(lambda request: httpx.Response(503)).reachable()


def test_driver_needs_a_value_scale():
    assert isinstance(TEMP.source, GribIndexed)
    with pytest.raises(ValueError, match='value scale'):
        drivers.GribIndexedDriver(replace(RADAR, id='bad'), TEMP.source)


def test_open_driver_picks_the_grib_driver_and_it_lists_offline():
    driver = drivers.open_driver(TEMP)
    try:
        assert isinstance(driver, drivers.GribIndexedDriver)
        assert driver.lists_offline
    finally:
        driver.close()


def test_temperature_layer_shape():
    assert TEMP.scale is not None and TEMP.scale.unit == '°F'
    assert TEMP.cadence == timedelta(hours=1)
    assert TEMP.frames_per_run == 48
    assert datetime.fromtimestamp(FRAME / 1000, tz=UTC) == REFERENCE
