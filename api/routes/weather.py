"""Weather-archive delivery: layer metadata, per-frame PMTiles, frame indexes.

Serves the rolling archive the fetcher (``tools/fetch_weather.py``) writes:
the registry's layer metadata (the time contract the frontend's playhead
resolves frames with), each frame's PMTiles by byte-range (the ``osm.pmtiles``
serving model — the browser range-reads only the tiles in view) and a JSON
index of a layer's available frame instants. Read-only; the archive is owned
by the ``weather-fetch`` timer. Archive health lives in the ``/data`` chunk
registry, not a bespoke status endpoint here.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from flask import Blueprint, Response, abort, jsonify, request, send_file

from api.params import ErrorResponse, error, parse_time
from common.timefmt import epoch_seconds, format_canonical, now_canonical
from weather import alerts, archive, registry, valuetiles
from weather.registry import RASTER_LAYERS, VECTOR_LAYERS, RasterLayer, VectorLayer

weather_bp = Blueprint('weather', __name__)


def _hex(rgb: tuple[int, int, int]) -> str:
    """An RGB triple as a CSS hex color."""
    return '#{:02x}{:02x}{:02x}'.format(*rgb)


def _describe_raster(layer: RasterLayer) -> dict[str, Any]:
    """One raster layer's metadata entry (see :func:`weather_layers`)."""
    count, oldest, newest = archive.frame_span(layer.id)
    scale = layer.scale
    return {
        'id': layer.id,
        'kind': 'raster',
        'label': layer.label,
        'attribution': layer.attribution,
        'cadence_ms': archive.duration_ms(layer.cadence),
        'max_age_ms': archive.duration_ms(layer.max_age),
        'retention_ms': archive.duration_ms(layer.retention),
        'min_zoom': layer.min_zoom,
        'max_zoom': layer.max_zoom,
        'bounds': [
            layer.lon_bounds[0],
            layer.lat_bounds[0],
            layer.lon_bounds[1],
            layer.lat_bounds[1],
        ],
        'encoding': 'value' if scale else 'color',
        'scale': (
            {
                'unit': scale.unit,
                'offset': scale.offset,
                'stops': [[value, _hex(rgb)] for value, rgb in scale.stops],
            }
            if scale
            else None
        ),
        'legend': [{'label': stop.label, 'color': stop.color} for stop in layer.legend],
        'frames': {
            'count': count,
            'oldest': oldest if count else None,
            'newest': newest if count else None,
        },
    }


def _describe_vector(layer: VectorLayer) -> dict[str, Any]:
    """One vector layer's metadata entry (see :func:`weather_layers`)."""
    return {
        'id': layer.id,
        'kind': 'vector',
        'label': layer.label,
        'attribution': layer.attribution,
        'history_ms': archive.duration_ms(layer.history) if layer.history else None,
    }


@weather_bp.get('/api/weather/layers')
def weather_layers() -> Response:
    """Every registered weather layer's metadata, in registry order.

    The registry is the one owner of a layer's time contract; the frontend
    reads it here rather than keeping a copy. A raster entry carries
    ``cadence_ms`` / ``max_age_ms`` (how the playhead resolves a frame),
    ``retention_ms``, the zoom range and ``bounds`` (``[west, south, east,
    north]``), its tile ``encoding`` — ``color`` (server-colored, with a
    ``legend`` of ``{label, color}`` swatches) or ``value`` (the palette index
    is the value: ``scale`` gives ``unit``, ``offset`` and the ramp ``stops``
    as ``[value, "#rrggbb"]``) — and a ``frames`` archive summary. A vector
    entry carries ``label`` / ``attribution`` and ``history_ms`` (how far back
    its feature history reaches; null = latest snapshot only).

    Returns:
        ``{generated_at, layers}``.
    """
    return jsonify(
        {
            'generated_at': now_canonical(),
            'layers': [
                *(_describe_raster(layer) for layer in RASTER_LAYERS.values()),
                *(_describe_vector(layer) for layer in VECTOR_LAYERS.values()),
            ],
        }
    )


@weather_bp.get('/tiles/weather/<layer>/<int:frame_ts>.pmtiles')
def weather_pmtiles(layer: str, frame_ts: int) -> Response:
    """Range-serve one frame's PMTiles archive.

    Mirrors ``osm_pmtiles``: ``conditional=True`` makes Werkzeug honor Range
    (206 Partial Content) with an mtime/size ETag, so pmtiles.js byte-range
    reads the header, directory, and individual tiles it needs. ``frame_ts`` is
    an ``int`` converter (digits only — no path traversal) and ``layer`` is
    gated against the registry.

    Args:
        layer: The raster layer id (e.g. ``radar``).
        frame_ts: The frame instant / archive key (epoch-ms).

    Returns:
        The PMTiles archive as a range-capable octet-stream.
    """
    if layer not in RASTER_LAYERS:
        abort(404)
    path = registry.frame_path(layer, frame_ts)
    if not path.exists():
        abort(404)
    return send_file(path, mimetype='application/octet-stream', conditional=True)


def _bound_ms(name: str) -> tuple[int | None, ErrorResponse | None]:
    """Read an optional ISO-8601 query param as an epoch-ms frame bound.

    Args:
        name: The query param (``start`` or ``end``).

    Returns:
        ``(ms, None)``, ``(None, None)`` when the param is absent, or
        ``(None, error_response)`` when it is malformed.
    """
    raw = request.args.get(name)
    if not raw:
        return None, None
    canonical, err = parse_time(raw, name)
    if err or canonical is None:
        return None, err
    return round(epoch_seconds(canonical) * 1000), None


@weather_bp.get('/api/weather/<layer>/frames')
def weather_frames(layer: str) -> Response | ErrorResponse:
    """Available frame instants for a layer, newest first.

    The full list spans the layer's retention. Two ways to
    trim it: ``?window=<hours>`` keeps the trailing window (a float — the
    cheap recent-only fetch), and ``?start=``/``?end=`` (ISO-8601, either or
    both, inclusive) keep an explicit span — what a time-window playhead reads.
    A caller resolving "the frame true at the window's left edge" widens
    ``start`` by the layer's max age itself.

    Args:
        layer: The raster layer id.

    Returns:
        ``{layer, generated_at, count, newest, oldest, frames}`` — ``frames``
        descending epoch-ms; ``newest``/``oldest`` null when nothing matches.
        400 on a malformed ``start``/``end``.
    """
    if layer not in RASTER_LAYERS:
        abort(404)
    frames = sorted(archive.existing_frames(layer), reverse=True)
    window = request.args.get('window', type=float)
    if window is not None:
        cutoff = int(datetime.now(UTC).timestamp() * 1000) - int(window * 3_600_000)
        frames = [f for f in frames if f >= cutoff]
    start_ms, err = _bound_ms('start')
    if err:
        return err
    end_ms, err = _bound_ms('end')
    if err:
        return err
    if start_ms is not None:
        frames = [f for f in frames if f >= start_ms]
    if end_ms is not None:
        frames = [f for f in frames if f <= end_ms]
    return jsonify(
        {
            'layer': layer,
            'generated_at': now_canonical(),
            'count': len(frames),
            'newest': frames[0] if frames else None,
            'oldest': frames[-1] if frames else None,
            'frames': frames,
        }
    )


@weather_bp.get('/api/weather/<layer>/value')
def weather_value(layer: str) -> Response | ErrorResponse:
    """A value-index layer's value at a point, read from an archived frame.

    Tap-for-value: the caller passes the frame it is showing, so the answer is
    the number behind the pixel on screen. ``?lat=&lon=`` in degrees,
    ``?frame=`` the frame key (epoch-ms).

    Args:
        layer: The raster layer id; 404 unless it is a value-index layer.

    Returns:
        ``{layer, frame, lat, lon, value, unit}`` — ``value`` null where the
        frame has no data. 400 on missing/malformed params, 404 when the
        frame is not archived.
    """
    spec = RASTER_LAYERS.get(layer)
    if spec is None or spec.scale is None:
        abort(404)
    lat = request.args.get('lat', type=float)
    lon = request.args.get('lon', type=float)
    frame = request.args.get('frame', type=int)
    if lat is None or lon is None or frame is None:
        return error('lat, lon and frame are required')
    if not (-85.0 <= lat <= 85.0 and -180.0 <= lon <= 180.0):
        return error('lat/lon out of range')
    try:
        value = valuetiles.value_at(spec, frame, lon, lat)
    except FileNotFoundError:
        abort(404)
    return jsonify(
        {
            'layer': layer,
            'frame': frame,
            'lat': lat,
            'lon': lon,
            'value': value,
            'unit': spec.scale.unit,
        }
    )


@weather_bp.get('/api/weather/<layer>/geojson')
def weather_geojson(layer: str) -> Response:
    """Serve a vector layer's stored GeoJSON snapshot, MapLibre-loadable.

    Returns the stored FeatureCollection with ``fetched_at`` (the snapshot's
    file mtime, canonical ms-UTC) injected as an extra member — valid GeoJSON,
    ignored by MapLibre, read by the view for the age label. An empty
    FeatureCollection (never fetched) keeps a MapLibre source and the frontend
    happy. The frontend drops features past their own ``expires``.

    Args:
        layer: The vector layer id (e.g. ``warnings``).

    Returns:
        The FeatureCollection plus ``fetched_at`` (null when never fetched).
    """
    if layer not in VECTOR_LAYERS:
        abort(404)
    path = registry.vector_path(layer)
    if not path.exists():
        return jsonify({'type': 'FeatureCollection', 'features': [], 'fetched_at': None})
    fc = json.loads(path.read_text())
    fc['fetched_at'] = format_canonical(datetime.fromtimestamp(path.stat().st_mtime, tz=UTC))
    return jsonify(fc)


@weather_bp.get('/api/weather/<layer>/history')
def weather_history(layer: str) -> Response | ErrorResponse:
    """A vector layer's features active at any point inside a span.

    What a playhead over a past window reads (the latest-snapshot route above
    only knows *now*). Each feature is slim — ``event`` / ``severity`` /
    ``headline`` / ``areaDesc`` — and carries ``id`` plus ``start_ms`` /
    ``end_ms``, the interval it was active over, so the caller filters to an
    instant itself (``start_ms <= t < end_ms``) without another request.
    Polygon-bearing features only: zone-only alerts cannot be drawn.

    Args:
        layer: The vector layer id; 404 unless it keeps a history.

    Returns:
        A FeatureCollection plus ``fetched_at`` (the last fold of the upstream
        feed, canonical ms-UTC; null before the first). 400 unless both
        ``start`` and ``end`` (ISO-8601, inclusive) are given and well-formed.
    """
    spec = VECTOR_LAYERS.get(layer)
    if spec is None or spec.history is None:
        abort(404)
    start_ms, err = _bound_ms('start')
    if err:
        return err
    end_ms, err = _bound_ms('end')
    if err:
        return err
    if start_ms is None or end_ms is None:
        return error('start and end are required')
    last = alerts.summary(layer).last_ingest_ms
    return jsonify(
        {
            'type': 'FeatureCollection',
            'features': alerts.query(layer, start_ms, end_ms),
            'fetched_at': (
                format_canonical(datetime.fromtimestamp(last / 1000, tz=UTC)) if last else None
            ),
        }
    )
