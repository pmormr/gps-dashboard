"""Tests for value-index tiles: the palette, the warp, and the no-fringe rule.

The warp is checked two ways on a small synthetic Lambert grid: a constant
field must come out as that one value or nothing (no blended fringe at the
domain edge or around holes, at any zoom), and a striped field must land each
stripe where the projection says it is.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from PIL import Image

from weather import geo, valuetiles
from weather.grib import IndexedField
from weather.lambert import LambertGrid, LambertProjection
from weather.mosaic import TILE_PX
from weather.registry import RADAR, RasterLayer, ValueScale

SCALE = ValueScale(
    unit='°F',
    offset=61,
    stops=(
        (-60.0, (0, 0, 100)),
        (0.0, (0, 0, 200)),
        (100.0, (200, 0, 0)),
        (194.0, (255, 255, 255)),
    ),
)

#: A 20 km grid over the central US (tangent cone at 25°N).
GRID = LambertGrid(
    nx=120,
    ny=90,
    lat1=30.0,
    lon1=250.0,
    lon_v=265.0,
    lat_in1=25.0,
    lat_in2=25.0,
    dx=20_000.0,
    dy=20_000.0,
    radius=6_371_200.0,
)

#: A layer whose bbox is wider than the grid, so the domain edge is inside it.
LAYER: RasterLayer = replace(
    RADAR,
    id='temp',
    lon_bounds=(-114.0, -80.0),
    lat_bounds=(26.0, 50.0),
    min_zoom=3,
    max_zoom=5,
    scale=SCALE,
)


def _field(data: bytes) -> IndexedField:
    return IndexedField(
        grid=GRID,
        reference_time=datetime(2026, 12, 23, tzinfo=UTC),
        forecast=timedelta(0),
        data=data,
    )


def _pixel(z: int, x0: int, y0: int, lon: float, lat: float) -> tuple[int, int]:
    """Canvas pixel of a lon/lat on a zoom's tile-snapped canvas."""
    mx, my = geo.lonlat_to_merc(lon, lat)
    span = 2 * geo.ORIGIN / 2**z / TILE_PX
    return int((mx + geo.ORIGIN) / span) - x0 * TILE_PX, int(
        (geo.ORIGIN - my) / span
    ) - y0 * TILE_PX


def test_index_of_rounds_offsets_and_clamps():
    assert valuetiles.index_of(SCALE, 32.4) == 93
    assert valuetiles.index_of(SCALE, 32.5) == 93  # banker's rounding, like round()
    assert valuetiles.index_of(SCALE, 33.5) == 95
    assert valuetiles.index_of(SCALE, -500.0) == 1
    assert valuetiles.index_of(SCALE, 500.0) == 255


def test_palette_interpolates_between_stops():
    colors = valuetiles.palette(SCALE)
    assert len(colors) == 768
    assert colors[:3] == [0, 0, 0]

    def at(value: int) -> list[int]:
        index = value + SCALE.offset
        return colors[index * 3 : index * 3 + 3]

    assert at(-60) == [0, 0, 100]
    assert at(-30) == [0, 0, 150]
    assert at(0) == [0, 0, 200]
    assert at(50) == [100, 0, 100]
    assert at(100) == [200, 0, 0]
    assert at(194) == [255, 255, 255]


def test_palette_holds_the_end_colors_outside_the_stops():
    narrow = ValueScale(unit='in', offset=1, stops=((10.0, (1, 2, 3)), (20.0, (11, 12, 13))))
    colors = valuetiles.palette(narrow)
    assert colors[3:6] == [1, 2, 3]  # value 0, below the first stop
    assert colors[255 * 3 :] == [11, 12, 13]  # value 254, above the last


@pytest.mark.parametrize('z', [5, 4, 3])
def test_constant_field_has_no_fringe_at_the_domain_edge(z):
    canvas, _x0, _y0 = valuetiles.render_level(_field(bytes([93]) * (GRID.nx * GRID.ny)), LAYER, z)
    assert canvas.mode == 'L'
    assert set(canvas.tobytes()) == {0, 93}


@pytest.mark.parametrize('z', [5, 4, 3])
def test_holes_leave_no_fringe(z):
    """Half the grid missing: nothing between "no data" and the value appears."""
    rows = [bytes([0] * 60 + [93] * 60)] * GRID.ny
    canvas, x0, y0 = valuetiles.render_level(_field(b''.join(rows)), LAYER, z)
    assert set(canvas.tobytes()) == {0, 93}
    proj = LambertProjection(GRID)
    inside = _pixel(z, x0, y0, *proj.lonlat(90, 45))
    hole = _pixel(z, x0, y0, *proj.lonlat(30, 45))
    assert canvas.getpixel(inside) == 93
    assert canvas.getpixel(hole) == 0


def test_hole_free_and_holed_paths_agree_away_from_the_holes():
    stripes = bytes(1 + (i // 6) * 5 for _row in range(GRID.ny) for i in range(GRID.nx))
    plain, x0, y0 = valuetiles.render_level(_field(stripes), LAYER, 5)
    holed_data = bytearray(stripes)
    holed_data[0] = 0
    holed, _, _ = valuetiles.render_level(_field(bytes(holed_data)), LAYER, 5)
    proj = LambertProjection(GRID)
    for i, j in [(20, 20), (60, 45), (100, 70)]:
        pixel = _pixel(5, x0, y0, *proj.lonlat(i, j))
        assert abs(holed.getpixel(pixel) - plain.getpixel(pixel)) <= 1


def test_stripes_land_where_the_projection_puts_them():
    """Column bands of the source grid appear at their lon/lat on the canvas."""
    band = 12
    stripes = bytes(1 + (i // band) * 10 for _row in range(GRID.ny) for i in range(GRID.nx))
    canvas, x0, y0 = valuetiles.render_level(_field(stripes), LAYER, 5)
    proj = LambertProjection(GRID)
    for j in (10, 45, 80):
        for column_band in range(GRID.nx // band):
            i = column_band * band + band / 2 - 0.5
            pixel = _pixel(5, x0, y0, *proj.lonlat(i, j))
            assert canvas.getpixel(pixel) == 1 + column_band * 10


def test_rows_are_north_up():
    """The field's first row is its northern edge."""
    data = bytes([200]) * GRID.nx + bytes([20]) * (GRID.nx * (GRID.ny - 1))
    canvas, x0, y0 = valuetiles.render_level(_field(data), LAYER, 5)
    proj = LambertProjection(GRID)
    north = _pixel(5, x0, y0, *proj.lonlat(60, GRID.ny - 1))
    south = _pixel(5, x0, y0, *proj.lonlat(60, 0))
    assert canvas.getpixel(north) > 100
    assert canvas.getpixel(south) == 20


def test_pyramid_yields_paletted_tiles_over_the_zoom_range():
    tiles = list(valuetiles.pyramid_tiles(_field(bytes([93]) * (GRID.nx * GRID.ny)), LAYER))
    assert {z for z, _x, _y, _tile in tiles} == {3, 4, 5}
    for z, x, y, tile in tiles:
        assert tile.mode == 'P'
        assert tile.size == (TILE_PX, TILE_PX)
        assert set(tile.tobytes()) <= {0, 93}
        assert tile.getpalette()[93 * 3 : 93 * 3 + 3] == valuetiles.palette(SCALE)[279:282]
        x0, y0, x1, y1 = geo.tile_range(z, LAYER.lon_bounds, LAYER.lat_bounds)
        assert x0 <= x <= x1 and y0 <= y <= y1


def test_pyramid_skips_tiles_with_no_data():
    """A layer bbox reaching far past the grid yields no all-empty tiles."""
    wide = replace(LAYER, lon_bounds=(-170.0, -60.0), min_zoom=5)
    tiles = list(valuetiles.pyramid_tiles(_field(bytes([93]) * (GRID.nx * GRID.ny)), wide))
    x0, y0, x1, y1 = geo.tile_range(5, wide.lon_bounds, wide.lat_bounds)
    assert 0 < len(tiles) < (x1 - x0 + 1) * (y1 - y0 + 1)
    assert all(tile.getbbox() is not None for _z, _x, _y, tile in tiles)


def test_pyramid_needs_a_value_scale():
    with pytest.raises(ValueError, match='not a value-index layer'):
        list(valuetiles.pyramid_tiles(_field(bytes(GRID.nx * GRID.ny)), RADAR))


def test_pyramid_tiles_pack_and_read_back(tmp_path, monkeypatch):
    """End to end: the packed tile still carries the value as its index."""
    import io

    from pmtiles.reader import MmapSource, Reader

    from weather import archive, registry

    monkeypatch.setenv('GPS_WEATHER_ARCHIVE_DIR', str(tmp_path))
    field = _field(bytes([93]) * (GRID.nx * GRID.ny))
    assert archive.pack_frame(LAYER, 1000, valuetiles.pyramid_tiles(field, LAYER)) > 0
    proj = LambertProjection(GRID)
    lon, lat = proj.lonlat(60, 45)
    x0, y0, _x1, _y1 = geo.tile_range(5, (lon, lon), (lat, lat))
    with open(registry.frame_path(LAYER.id, 1000), 'rb') as f:
        tile = Image.open(io.BytesIO(Reader(MmapSource(f)).get(5, x0, y0)))
    px, py = _pixel(5, x0, y0, lon, lat)
    assert tile.mode == 'P'
    assert tile.getpixel((px, py)) == 93


def test_value_at_reads_the_number_behind_the_pixel(tmp_path, monkeypatch):
    from weather import archive

    monkeypatch.setenv('GPS_WEATHER_ARCHIVE_DIR', str(tmp_path))
    stripes = bytes(1 + (i // 12) * 10 for _row in range(GRID.ny) for i in range(GRID.nx))
    archive.pack_frame(LAYER, 1000, valuetiles.pyramid_tiles(_field(stripes), LAYER))
    proj = LambertProjection(GRID)
    for band in (1, 4, 8):
        lon, lat = proj.lonlat(band * 12 + 5.5, 45)
        assert valuetiles.value_at(LAYER, 1000, lon, lat) == 1 + band * 10 - SCALE.offset


def test_value_at_is_none_off_the_grid_and_in_a_hole(tmp_path, monkeypatch):
    from weather import archive

    monkeypatch.setenv('GPS_WEATHER_ARCHIVE_DIR', str(tmp_path))
    rows = [bytes([0] * 60 + [93] * 60)] * GRID.ny
    archive.pack_frame(LAYER, 1000, valuetiles.pyramid_tiles(_field(b''.join(rows)), LAYER))
    proj = LambertProjection(GRID)
    assert valuetiles.value_at(LAYER, 1000, *proj.lonlat(30, 45)) is None  # the hole
    assert valuetiles.value_at(LAYER, 1000, -150.0, 60.0) is None  # no tile there
    assert valuetiles.value_at(LAYER, 1000, *proj.lonlat(90, 45)) == 93 - SCALE.offset


def test_value_at_needs_an_archived_value_frame(tmp_path, monkeypatch):
    monkeypatch.setenv('GPS_WEATHER_ARCHIVE_DIR', str(tmp_path))
    with pytest.raises(FileNotFoundError):
        valuetiles.value_at(LAYER, 4242, -100.0, 40.0)
    with pytest.raises(ValueError, match='not a value-index layer'):
        valuetiles.value_at(RADAR, 4242, -100.0, 40.0)
