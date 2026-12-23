"""Value-index tiles: a decoded grid → a Web-Mercator pyramid of palette PNGs.

A value-index layer's tile is a palette image whose index *is* the value
(``weather.registry.ValueScale``): one encode serves the colors (the palette
is the ramp) and tap-for-value (read the index), and a ramp change is a
palette rewrite, not a re-decode.

The pyramid is built by resampling the **source grid** once per zoom — the
grid box-reduced to that zoom's resolution, then warped from its
Lambert-conformal plane onto the tile-snapped Mercator canvas with a mesh
transform. Reducing an already-warped master instead would average indices
across the no-data edge and paint a false cold fringe. Fields with holes
inside them (a forecast grid with no values over open water) get the same
care at every hole: resampling is weighted by coverage, so a pixel is the mean
of the *present* neighbors or nothing at all.
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from typing import Any

from PIL import Image, ImageMath
from pmtiles.reader import MmapSource, Reader

from weather import geo, registry
from weather.grib import NO_DATA, IndexedField
from weather.lambert import LambertProjection
from weather.mosaic import TILE_PX
from weather.registry import RasterLayer, ValueScale

#: Mesh cell edge in output pixels: the projection is evaluated at the cell
#: corners and interpolated inside (sub-pixel error at this size).
MESH_PX = 16

#: A resampled pixel is kept when at least this share of what it was
#: averaged from held data.
_MIN_COVERAGE = 0.5

Tile = tuple[int, int, int, Image.Image]


def index_of(scale: ValueScale, value: float) -> int:
    """The palette index of a value: rounded, offset, clamped into 1..255.

    Args:
        scale: The layer's value scale.
        value: The value, in the scale's unit.

    Returns:
        The index (never 0 — that is "no data").
    """
    return min(255, max(1, round(value) + scale.offset))


def palette(scale: ValueScale) -> list[int]:
    """The 256-entry RGB palette of a value scale (index 0 unused).

    Each index's color is interpolated between the stops around its value;
    values outside the stops take the nearest stop's color.

    Args:
        scale: The layer's value scale.

    Returns:
        768 ints, ``[r0, g0, b0, r1, …]``, as ``Image.putpalette`` takes.
    """
    stops = scale.stops
    out = [0, 0, 0]
    for index in range(1, 256):
        value = index - scale.offset
        if value <= stops[0][0]:
            out += stops[0][1]
            continue
        if value >= stops[-1][0]:
            out += stops[-1][1]
            continue
        for (v0, c0), (v1, c1) in zip(stops, stops[1:], strict=False):
            if v0 <= value <= v1:
                t = (value - v0) / (v1 - v0)
                out += [round(a + (b - a) * t) for a, b in zip(c0, c1, strict=True)]
                break
    return out


def _weighted(values: Image.Image, coverage: Image.Image) -> Image.Image:
    """Turn a resampled (value × coverage, coverage) pair back into indices.

    Both inputs are float images resampled the same way from a field whose
    missing points contributed zero; dividing restores the mean of the points
    that were present.
    """

    def combine(args: dict[str, Any]) -> Any:
        value, cover = args['value'], args['cover']
        kept = cover >= _MIN_COVERAGE
        return args['convert'](args['int'](value / args['max'](cover, 1e-6) + 0.5) * kept, 'L')

    indices: Image.Image = ImageMath.lambda_eval(combine, value=values, cover=coverage)
    return indices


def _reduce(grid: Image.Image, holes: bool, factor: int) -> tuple[Image.Image, Image.Image | None]:
    """Box-reduce the source grid for a zoom, tracking coverage when it has holes.

    Returns:
        ``(values, coverage)`` — ``coverage`` is None for a hole-free field,
        whose plain ``L`` image needs no weighting.
    """
    if not holes:
        return (grid if factor == 1 else grid.reduce(factor)), None
    values = grid.convert('F')
    cover = grid.point(lambda index: 1 if index else 0).convert('F')
    if factor == 1:
        return values, cover
    return values.reduce(factor), cover.reduce(factor)


def _mesh(
    projection: LambertProjection, z: int, x0: int, y0: int, width: int, height: int, factor: int
) -> list[tuple[tuple[int, int, int, int], tuple[float, ...]]]:
    """The mesh mapping a zoom's Mercator canvas onto the reduced source grid.

    One projection per mesh node; each cell's source quad is its four corner
    nodes (NW, SW, SE, NE — Pillow's order).
    """
    span = 2 * geo.ORIGIN / 2**z / TILE_PX
    ny = projection.grid.ny

    def source(px: int, py: int) -> tuple[float, float]:
        lon = geo.merc_to_lon(-geo.ORIGIN + (x0 * TILE_PX + px) * span)
        lat = geo.merc_to_lat(geo.ORIGIN - (y0 * TILE_PX + py) * span)
        i, j = projection.ij(lon, lat)
        return (i + 0.5) / factor, (ny - 0.5 - j) / factor

    xs = [*range(0, width, MESH_PX), width]
    ys = [*range(0, height, MESH_PX), height]
    nodes = [[source(px, py) for px in xs] for py in ys]
    return [
        (
            (xs[c], ys[r], xs[c + 1], ys[r + 1]),
            (*nodes[r][c], *nodes[r + 1][c], *nodes[r + 1][c + 1], *nodes[r][c + 1]),
        )
        for r in range(len(ys) - 1)
        for c in range(len(xs) - 1)
    ]


def render_level(field: IndexedField, layer: RasterLayer, z: int) -> tuple[Image.Image, int, int]:
    """Warp a field onto one zoom's tile-snapped Mercator canvas.

    Args:
        field: The decoded field.
        layer: The layer (bbox + native zoom).
        z: The zoom to render.

    Returns:
        ``(canvas, x0, y0)`` — an ``L`` image of palette indices covering the
        layer's tile range at ``z``, and that range's first column and row.
    """
    grid = field.grid
    source = Image.frombytes('L', (grid.nx, grid.ny), field.data)
    holes = NO_DATA in field.data
    factor = 2 ** (layer.max_zoom - z)
    x0, y0, x1, y1 = geo.tile_range(z, layer.lon_bounds, layer.lat_bounds)
    size = ((x1 - x0 + 1) * TILE_PX, (y1 - y0 + 1) * TILE_PX)
    mesh = _mesh(LambertProjection(grid), z, x0, y0, *size, factor)

    def warp(image: Image.Image) -> Image.Image:
        return image.transform(
            size, Image.Transform.MESH, mesh, Image.Resampling.BILINEAR, fillcolor=0
        )

    values, coverage = _reduce(source, holes, factor)
    if coverage is None:
        return warp(values), x0, y0
    return _weighted(warp(values), warp(coverage)), x0, y0


def pyramid_tiles(field: IndexedField, layer: RasterLayer) -> Iterator[Tile]:
    """Yield every non-empty tile of a value-index layer's pyramid.

    Args:
        field: The decoded field (palette indices on its source grid).
        layer: The layer — bbox, zoom range, and the ``scale`` whose palette
            the tiles carry.

    Yields:
        ``(z, x, y, tile)`` — ``P``-mode tiles whose index is the value,
        ready for ``archive.pack_frame`` (which writes index 0 transparent).

    Raises:
        ValueError: The layer has no value scale.
    """
    if layer.scale is None:
        raise ValueError(f'layer {layer.id} is not a value-index layer')
    colors = palette(layer.scale)
    for z in range(layer.max_zoom, layer.min_zoom - 1, -1):
        canvas, x0, y0 = render_level(field, layer, z)
        for tx in range(canvas.width // TILE_PX):
            for ty in range(canvas.height // TILE_PX):
                tile = canvas.crop(
                    (tx * TILE_PX, ty * TILE_PX, (tx + 1) * TILE_PX, (ty + 1) * TILE_PX)
                )
                if tile.getbbox() is None:
                    continue
                tile = tile.convert('P')
                tile.putpalette(colors)
                yield z, x0 + tx, y0 + ty, tile


def value_at(layer: RasterLayer, frame_ms: int, lon: float, lat: float) -> float | None:
    """Read a value-index layer's value at a point from an archived frame.

    The tile encoding *is* the data, so the answer comes from the same archive
    the map draws: the native-zoom tile holding the point, the palette index
    at its pixel, minus the scale's offset.

    Args:
        layer: A value-index layer.
        frame_ms: The frame instant (an archived frame key).
        lon: Longitude in degrees.
        lat: Latitude in degrees.

    Returns:
        The value in the scale's unit, or None where the frame has no data
        (outside the grid, or a hole in it).

    Raises:
        ValueError: The layer has no value scale.
        FileNotFoundError: The frame is not in the archive.
    """
    if layer.scale is None:
        raise ValueError(f'layer {layer.id} is not a value-index layer')
    z = layer.max_zoom
    mx, my = geo.lonlat_to_merc(lon, lat)
    span = 2 * geo.ORIGIN / 2**z
    column, row = (mx + geo.ORIGIN) / span, (geo.ORIGIN - my) / span
    x, y = int(column), int(row)
    if not (0 <= x < 2**z and 0 <= y < 2**z):
        return None
    with open(registry.frame_path(layer.id, frame_ms), 'rb') as archive:
        data = Reader(MmapSource(archive)).get(z, x, y)
    if data is None:
        return None
    tile = Image.open(io.BytesIO(data))
    if tile.mode != 'P':
        raise ValueError(f'layer {layer.id} frame {frame_ms} is not a value-index tile')
    index = tile.getpixel((int((column - x) * TILE_PX), int((row - y) * TILE_PX)))
    if not isinstance(index, int) or index == NO_DATA:
        return None
    return float(index - layer.scale.offset)
