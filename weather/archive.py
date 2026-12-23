"""Per-frame PMTiles packing + rolling-retention prune for a raster layer.

Each frame is one PMTiles archive named by its epoch-ms frame key, written
tmp-then-renamed so a reader never sees a partial file (the ``_atomic_write``
convention). One file per frame keeps the inode count flat and reuses the exact
``osm.pmtiles`` byte-range serving path. Tiles are PNG with ``Compression.NONE``
(PNG is already deflated) and written in ascending tile-id order so the archive
is clustered.
"""

from __future__ import annotations

import io
import json
import os
from collections.abc import Iterable
from datetime import timedelta
from pathlib import Path
from typing import Any

from PIL import Image
from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import Writer

from weather import geo, registry
from weather.mosaic import TILE_PX
from weather.registry import RasterLayer


def duration_ms(span: timedelta) -> int:
    """A duration in whole milliseconds (frame keys are epoch-ms)."""
    return round(span.total_seconds() * 1000)


def _encode_png(tile: Image.Image) -> bytes:
    """Encode a tile as a palette PNG8.

    A server-colored (RGBA) tile is quantized with FASTOCTREE: radar carries a
    small fixed color ramp (plus antialiased edge blends), so 256 RGBA palette
    entries are visually lossless (verified on a live frame: transparent pixels
    survive exactly; worst-tile color deltas are invisible). Vs the RGBA
    ``optimize=True`` encode this replaced: ~8× cheaper to encode and ~68%
    smaller on the wire — the per-frame CPU and the slow-link delivery cost are
    the same lever.

    A value-index tile arrives already paletted (mode ``P`` — the index is the
    value, ``weather/valuetiles.py``) and is written as-is with index 0
    transparent: quantizing it would renumber the indices and destroy the data.
    """
    buf = io.BytesIO()
    if tile.mode == 'P':
        tile.save(buf, format='PNG', transparency=0)
    else:
        tile.quantize(colors=256, method=Image.Quantize.FASTOCTREE).save(buf, format='PNG')
    return buf.getvalue()


def pack_frame(
    layer: RasterLayer, frame_ms: int, tiles: Iterable[tuple[int, int, int, Image.Image]]
) -> int:
    """Pack one frame's tiles into a PMTiles archive, written atomically.

    Args:
        layer: The layer being captured (id, bbox, attribution).
        frame_ms: The frame instant / archive key (epoch-ms).
        tiles: ``(z, x, y, image)`` tuples — the sparse pyramid.

    Returns:
        The number of data tiles. Zero means the frame carried no data
        (nothing over the whole bbox): by default no archive is written, so
        the frame is re-attempted on a later run; a ``keep_empty`` layer
        instead gets an archive holding one transparent tile — the frame
        exists and says "nothing there".
    """
    encoded = sorted(
        ((zxy_to_tileid(z, x, y), _encode_png(img)) for z, x, y, img in tiles),
        key=lambda t: t[0],
    )
    count = len(encoded)
    if not encoded:
        if not layer.keep_empty:
            return 0
        x0, y0, _x1, _y1 = geo.tile_range(layer.min_zoom, layer.lon_bounds, layer.lat_bounds)
        blank = Image.new('RGBA', (TILE_PX, TILE_PX), (0, 0, 0, 0))
        encoded = [(zxy_to_tileid(layer.min_zoom, x0, y0), _encode_png(blank))]

    dest = registry.frame_path(layer.id, frame_ms)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f'{dest.name}.{os.getpid()}.tmp')
    try:
        with open(tmp, 'wb') as f:
            writer = Writer(f)
            for tileid, data in encoded:
                writer.write_tile(tileid, data)
            header = {
                'tile_type': TileType.PNG,
                'tile_compression': Compression.NONE,
                'min_lon_e7': round(layer.lon_bounds[0] * 1e7),
                'min_lat_e7': round(layer.lat_bounds[0] * 1e7),
                'max_lon_e7': round(layer.lon_bounds[1] * 1e7),
                'max_lat_e7': round(layer.lat_bounds[1] * 1e7),
            }
            writer.finalize(header, {'attribution': layer.attribution, 'frame_ms': frame_ms})
        # nginx direct-serves the archive as www-data — every frame must be
        # world-readable by construction (not umask-dependent), or it 403s.
        os.chmod(tmp, 0o644)
        tmp.replace(dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return count


def existing_frames(layer_id: str) -> set[int]:
    """Frame keys already on disk for a layer (epoch-ms stems of ``*.pmtiles``)."""
    directory = registry.layer_dir(layer_id)
    if not directory.is_dir():
        return set()
    frames: set[int] = set()
    for path in directory.glob('*.pmtiles'):
        try:
            frames.add(int(path.stem))
        except ValueError:
            continue
    return frames


def select_expired(frame_keys: Iterable[int], now_ms: int, retention: timedelta) -> list[int]:
    """Frame keys older than the retention window (pure — testable without disk).

    Args:
        frame_keys: Candidate frame keys (epoch-ms).
        now_ms: Current time in epoch-ms.
        retention: The rolling-archive window.

    Returns:
        Expired keys, ascending.
    """
    cutoff = now_ms - duration_ms(retention)
    return sorted(k for k in frame_keys if k < cutoff)


def is_due(layer: RasterLayer, frame_keys: Iterable[int], now_ms: int) -> bool:
    """Whether a layer's next frame can exist upstream yet (pure).

    The fetcher's timer ticks faster than an hourly or daily product
    publishes; polling such a source every tick is wasted requests. A layer is
    due once ``newest on disk + cadence + publish_lag`` has passed — always,
    when nothing is on disk.

    Args:
        layer: The layer (cadence + publish lag).
        frame_keys: Frame keys already on disk.
        now_ms: Current time in epoch-ms.

    Returns:
        True when the fetcher should poll the source.
    """
    newest = max(frame_keys, default=None)
    if newest is None:
        return True
    return newest + duration_ms(layer.cadence + layer.publish_lag) <= now_ms


def prune(layer: RasterLayer, now_ms: int) -> list[int]:
    """Delete frames older than the layer's retention window.

    Pruned before fetching so a full disk can't wedge capture.

    Args:
        layer: The layer to prune.
        now_ms: Current time in epoch-ms.

    Returns:
        The frame keys removed.
    """
    expired = select_expired(existing_frames(layer.id), now_ms, layer.retention)
    for key in expired:
        registry.frame_path(layer.id, key).unlink(missing_ok=True)
    return expired


def select_superseded(frame_keys: Iterable[int], issued: Iterable[int]) -> list[int]:
    """Frames a new forecast issuance replaces without rewriting (pure).

    An issuance carries a frame per valid time; an older one may have had
    frames at hours the new one skips (the hourly → 3-hourly boundary moves
    with the issuance). Those are stale forecasts from its first valid time
    on — while frames *before* it are the earlier issuance's recent past,
    left to the retention prune.

    Args:
        frame_keys: Frame keys on disk.
        issued: The new issuance's frame keys.

    Returns:
        Keys to delete, ascending.
    """
    new = set(issued)
    if not new:
        return []
    first = min(new)
    return sorted(k for k in frame_keys if k >= first and k not in new)


def issuance_state_path(layer_id: str) -> Path:
    """Path to an issuance layer's bookkeeping (last check + issuance held)."""
    return registry.layer_dir(layer_id) / 'issuance.json'


def read_issuance_state(layer_id: str) -> dict[str, Any]:
    """An issuance layer's bookkeeping, or ``{}`` before its first fetch."""
    try:
        state = json.loads(issuance_state_path(layer_id).read_text())
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def write_issuance_state(layer_id: str, state: dict[str, Any]) -> None:
    """Replace an issuance layer's bookkeeping atomically."""
    dest = issuance_state_path(layer_id)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f'{dest.name}.{os.getpid()}.tmp')
    tmp.write_text(json.dumps(state))
    tmp.replace(dest)


def frame_span(layer_id: str) -> tuple[int, int, int]:
    """Archive summary for a layer: ``(count, oldest_ms, newest_ms)``.

    Used by the ``/data`` freshness probe. ``(0, 0, 0)`` when empty.
    """
    frames = existing_frames(layer_id)
    if not frames:
        return 0, 0, 0
    return len(frames), min(frames), max(frames)
