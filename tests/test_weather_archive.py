"""Tests for per-frame PMTiles packing + rolling retention.

The pack round-trip reads the archive back with the pmtiles reader to prove the
written file is valid and range-addressable (the same reader pmtiles.js is a
port of), and the retention helpers are pinned as pure math plus a disk prune.
"""

import io
from dataclasses import replace
from datetime import timedelta

import pytest
from PIL import Image
from pmtiles.reader import MmapSource, Reader
from pmtiles.tile import Compression, TileType

from weather import archive, geo, registry
from weather.registry import RADAR


@pytest.fixture
def archive_root(tmp_path, monkeypatch):
    monkeypatch.setenv('GPS_WEATHER_ARCHIVE_DIR', str(tmp_path))
    return tmp_path


DAY_MS = 86_400_000


def _tile(color) -> Image.Image:
    return Image.new('RGBA', (256, 256), color)


def test_select_expired_is_pure():
    now = 1_000 * DAY_MS  # day 1000
    keys = [now, now - 5 * DAY_MS, now - 20 * DAY_MS]
    expired = archive.select_expired(keys, now, retention=timedelta(days=14))
    assert expired == [now - 20 * DAY_MS]


def test_pack_frame_empty_writes_nothing(archive_root):
    n = archive.pack_frame(RADAR, 1234, [])
    assert n == 0
    assert not registry.frame_path(RADAR.id, 1234).exists()


def test_pack_frame_roundtrip(archive_root):
    tiles = [
        (8, 40, 90, _tile((255, 0, 0, 255))),
        (8, 41, 90, _tile((0, 255, 0, 255))),
        (2, 0, 1, _tile((0, 0, 255, 255))),
    ]
    n = archive.pack_frame(RADAR, 1785267488000, tiles)
    assert n == 3
    path = registry.frame_path(RADAR.id, 1785267488000)
    assert path.exists()

    with open(path, 'rb') as f:
        reader = Reader(MmapSource(f))
        header = reader.header()
        assert header['tile_type'] == TileType.PNG
        assert header['tile_compression'] == Compression.NONE
        assert header['min_zoom'] == 2
        assert header['max_zoom'] == 8
        assert reader.metadata()['frame_ms'] == 1785267488000
        # Every written tile is addressable and decodes.
        for z, x, y, _img in tiles:
            data = reader.get(z, x, y)
            assert data is not None
            assert Image.open(io.BytesIO(data)).size == (256, 256)
        # A tile we never wrote is absent.
        assert reader.get(8, 42, 90) is None


def test_pack_frame_atomic_no_tmp_left(archive_root):
    archive.pack_frame(RADAR, 42, [(8, 40, 90, _tile((1, 2, 3, 255)))])
    leftovers = list(registry.layer_dir(RADAR.id).glob('*.tmp'))
    assert leftovers == []


def test_existing_frames_and_span(archive_root):
    assert archive.existing_frames(RADAR.id) == set()
    assert archive.frame_span(RADAR.id) == (0, 0, 0)
    for key in (100, 200, 300):
        archive.pack_frame(RADAR, key, [(8, 40, 90, _tile((1, 1, 1, 255)))])
    assert archive.existing_frames(RADAR.id) == {100, 200, 300}
    assert archive.frame_span(RADAR.id) == (3, 100, 300)


def test_prune_removes_only_expired(archive_root):
    now = 1_000 * DAY_MS
    fresh = now - archive.duration_ms(RADAR.retention) // 2
    stale = now - archive.duration_ms(RADAR.retention + timedelta(days=29))
    for key in (fresh, stale):
        archive.pack_frame(RADAR, key, [(8, 40, 90, _tile((1, 1, 1, 255)))])
    removed = archive.prune(RADAR, now)
    assert removed == [stale]
    assert archive.existing_frames(RADAR.id) == {fresh}


def test_is_due_when_archive_empty():
    assert archive.is_due(RADAR, [], now_ms=0)


def test_is_due_waits_for_cadence_plus_publish_lag():
    hourly = replace(RADAR, cadence=timedelta(hours=1), publish_lag=timedelta(minutes=45))
    newest = 10 * 3_600_000
    step = archive.duration_ms(timedelta(hours=1, minutes=45))
    assert not archive.is_due(hourly, [newest - 3_600_000, newest], newest + step - 1)
    assert archive.is_due(hourly, [newest - 3_600_000, newest], newest + step)


def test_value_index_tile_keeps_its_indices(archive_root):
    """A paletted tile is the data: packing must not renumber its indices."""
    tile = Image.new('P', (256, 256), 0)
    tile.putpalette([0, 0, 0] + [10, 20, 30] * 255)
    tile.paste(93, (0, 0, 128, 256))
    archive.pack_frame(RADAR, 7, [(6, 12, 24, tile)])
    with open(registry.frame_path(RADAR.id, 7), 'rb') as f:
        data = Reader(MmapSource(f)).get(6, 12, 24)
    out = Image.open(io.BytesIO(data))
    assert out.mode == 'P'
    assert out.getpixel((10, 10)) == 93
    assert out.getpixel((200, 10)) == 0
    assert out.info['transparency'] == 0


def test_keep_empty_layer_archives_an_empty_frame(archive_root):
    """ "Nothing there" is a frame: it exists, and holds one transparent tile."""
    layer = replace(RADAR, id='rain', keep_empty=True)
    assert archive.pack_frame(layer, 9, []) == 0
    assert archive.existing_frames('rain') == {9}
    x0, y0, _x1, _y1 = geo.tile_range(layer.min_zoom, layer.lon_bounds, layer.lat_bounds)
    with open(registry.frame_path('rain', 9), 'rb') as f:
        tile = Image.open(io.BytesIO(Reader(MmapSource(f)).get(layer.min_zoom, x0, y0)))
    assert tile.convert('RGBA').getextrema()[3] == (0, 0)
