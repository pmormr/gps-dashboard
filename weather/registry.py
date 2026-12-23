"""The weather-layer registry — radar is entry one.

Every layer the subsystem captures is one entry here (the ``api/sensor_schema``
and ``updater/chunks`` pattern): a declarative spec naming its capture
geometry, time contract, retention, and — as a separate *source spec* — how its
frames are fetched. The fetcher, the delivery routes, the ``/data`` chunks and
``/api/weather/layers`` all read it. Adding a raster layer is adding a
:class:`RasterLayer`; a new upstream *kind* is a new source spec plus its
driver in ``weather/drivers.py`` (see plans/data-layers-plan.md).

Path resolution lives here too so the fetcher (writer) and the Flask route
(reader) resolve the same archive location from one place.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

#: NWS MRMS quality-controlled base reflectivity ImageServer (public, no key).
#: The documented machine backend behind radar.weather.gov; Web-Mercator native.
RADAR_SERVICE_URL = (
    'https://mapservices.weather.noaa.gov/eventdriven/rest/services/'
    'radar/radar_base_reflectivity_time/ImageServer'
)


#: Rolling-archive window shared by every weather layer unless its entry
#: argues otherwise (plans/data-layers-plan.md L13).
RETENTION = timedelta(days=30)


@dataclass(frozen=True)
class ImageServerTime:
    """Source spec: a time-enabled ArcGIS ImageServer (radar's shape).

    The catalog ``query`` enumerates frames by ``idp_validtime`` and
    ``exportImage`` takes that same instant as its ``time``.

    Attributes:
        service_url: ImageServer base URL (``exportImage``/``query``).
        subset: The ``idp_subset`` catalog filter isolating one region per
            cycle (``CONUS`` excludes AK/HI/Caribbean — one raster per frame).
        export_max_h: The service's ``maxImageHeight`` export cap; the master
            splits into ``ceil(height / export_max_h)`` vertical strips.
    """

    service_url: str
    subset: str
    export_max_h: int


#: Every source kind a raster layer can name. Grows by one spec (and one
#: driver) per new upstream kind.
SourceSpec = ImageServerTime


@dataclass(frozen=True)
class LegendStop:
    """One swatch of a server-colored layer's legend.

    Attributes:
        label: What the color means (``"40 dBZ"``).
        color: CSS hex color.
    """

    label: str
    color: str


@dataclass(frozen=True)
class ValueScale:
    """How a value-index layer's palette indices map to physical values.

    Tiles of such a layer are palette PNGs whose index *is* the value:
    ``value = index - offset`` in ``unit``, index 0 = no data (transparent),
    and the palette is the color ramp interpolated between ``stops``.

    Attributes:
        unit: Display unit of the decoded value (``"°F"``).
        offset: Added to a value to get its palette index (1..255).
        stops: ``(value, (r, g, b))`` ramp stops, ascending by value, spanning
            every representable value (``1 - offset`` … ``255 - offset``).
    """

    unit: str
    offset: int
    stops: tuple[tuple[float, tuple[int, int, int]], ...]


#: The temperature ramp, °F: palette index = °F + 61, so 1..255 spans
#: −60…194 °F in whole degrees. Observed and forecast temperature share it
#: (one ramp both sides of now — plans/data-layers-plan.md T3).
TEMPERATURE_SCALE = ValueScale(
    unit='°F',
    offset=61,
    stops=(
        (-60.0, (145, 60, 160)),
        (-20.0, (200, 150, 220)),
        (0.0, (240, 240, 250)),
        (15.0, (120, 150, 230)),
        (32.0, (60, 200, 230)),
        (45.0, (60, 180, 110)),
        (60.0, (190, 220, 80)),
        (72.0, (250, 230, 70)),
        (85.0, (245, 150, 50)),
        (100.0, (220, 50, 40)),
        (115.0, (140, 20, 60)),
        (194.0, (60, 0, 40)),
    ),
)


@dataclass(frozen=True)
class RasterLayer:
    """A capture-while-online raster weather layer (radar and its kin).

    Attributes:
        id: Stable identifier — archive subdirectory, API path segment, chunk
            id suffix. Digits-and-lowercase; no path separators.
        label: Human name for the UI.
        source: How frames are enumerated and fetched (a source spec).
        lon_bounds: ``(west, east)`` capture longitudes in degrees.
        lat_bounds: ``(south, north)`` capture latitudes in degrees.
        min_zoom: Shallowest pyramid zoom to slice.
        max_zoom: Native/deepest pyramid zoom (radar ≈ z8 at 565 m/px).
        cadence: Nominal spacing between frames.
        max_age: How long a frame stays true after its instant — the layer's
            physics; the playhead draws nothing past it.
        retention: Rolling-archive window; older frames are pruned.
        attribution: Credit string baked into each PMTiles archive's metadata.
        publish_lag: How long after its instant a frame appears upstream; the
            fetcher does not poll before ``newest + cadence + publish_lag``.
        frames_per_run: Cap on frames captured per fetcher run (newest first),
            so a long backfill spreads across ticks; None = all missing.
        scale: Present on value-index layers (the palette index is the value);
            None = server-colored tiles, quantized to PNG8.
        legend: Legend swatches of a server-colored layer (a value-index
            layer's legend is its ``scale``).
    """

    id: str
    label: str
    source: SourceSpec
    lon_bounds: tuple[float, float]
    lat_bounds: tuple[float, float]
    min_zoom: int
    max_zoom: int
    cadence: timedelta
    max_age: timedelta
    retention: timedelta
    attribution: str
    publish_lag: timedelta = timedelta(0)
    frames_per_run: int | None = None
    scale: ValueScale | None = None
    legend: tuple[LegendStop, ...] = ()


@dataclass(frozen=True)
class VectorLayer:
    """A vector weather layer (warnings and its kin).

    The lightweight half of the registry: fetch a GeoJSON FeatureCollection,
    overwrite the latest snapshot, render as a MapLibre fill/line. Off-grid it
    shows the last snapshot; the frontend drops features past their own
    ``expires``. A layer with a ``history`` window also keeps every feature it
    has seen, with the interval it was active over.

    Attributes:
        id: Stable identifier — archive subdirectory + API path segment.
        label: Human name for the UI.
        source_url: The GeoJSON endpoint (api.weather.gov emits ``application/geo+json``).
        attribution: Credit string.
        history: How long a feature is kept after it stopped being active
            (the rolling store in ``weather/alerts.py`` — what a playhead over
            a past window reads); None = keep-latest only.
    """

    id: str
    label: str
    source_url: str
    attribution: str
    history: timedelta | None = None


#: Layer one. The CONUS bbox is the plan estimate; the fetcher snaps it outward
#: to the z8 tile lattice (P0: → master 11008×5888, 2 vertical exports).
RADAR = RasterLayer(
    id='radar',
    label='Radar',
    source=ImageServerTime(service_url=RADAR_SERVICE_URL, subset='CONUS', export_max_h=4100),
    lon_bounds=(-126.3, -66.9),
    lat_bounds=(24.9, 49.4),
    min_zoom=2,
    max_zoom=8,
    # ~7 min upstream cycles; an echo is stale within a couple of them, so
    # radar vanishes in capture gaps instead of holding a wrong picture.
    cadence=timedelta(minutes=7),
    max_age=timedelta(minutes=15),
    # The playhead inside Map's time window gives older radar a use ("the
    # weather when I drove this"); order 17 GB at the PNG8 frame size.
    retention=RETENTION,
    attribution='NOAA/NWS MRMS base reflectivity',
)

#: Registry of raster layers, keyed by id. Grows per plans/data-layers-plan.md.
RASTER_LAYERS: dict[str, RasterLayer] = {RADAR.id: RADAR}

#: Watches/warnings/advisories — the vector pipeline. The nationwide
#: active-alerts feed; storm-based alerts carry polygons (zone-only alerts have
#: null geometry and don't render — a documented limitation, not a fault).
WARNINGS = VectorLayer(
    id='warnings',
    label='Watches & warnings',
    source_url='https://api.weather.gov/alerts/active',
    attribution='NOAA/NWS',
    history=RETENTION,
)

#: Registry of vector layers, keyed by id.
VECTOR_LAYERS: dict[str, VectorLayer] = {WARNINGS.id: WARNINGS}


def archive_root() -> Path:
    """Resolve the weather archive root.

    ``GPS_WEATHER_ARCHIVE_DIR`` on the Pi points at the NVMe cache; the local
    default sits beside the other gps-dashboard caches. Read at call time so a
    test or env override follows. The archive is ephemeral and
    rebuild-worthless — deliberately outside the DB backup path.

    Returns:
        The directory holding one subdirectory per layer.
    """
    return Path(
        os.environ.get(
            'GPS_WEATHER_ARCHIVE_DIR', str(Path.home() / '.cache' / 'gps-dashboard' / 'weather')
        )
    )


def layer_dir(layer_id: str) -> Path:
    """Directory holding one layer's per-frame PMTiles archives."""
    return archive_root() / layer_id


def frame_path(layer_id: str, frame_ms: int) -> Path:
    """Path to one frame's PMTiles archive (named by its epoch-ms frame key)."""
    return layer_dir(layer_id) / f'{frame_ms}.pmtiles'


def vector_path(layer_id: str) -> Path:
    """Path to a vector layer's latest GeoJSON snapshot."""
    return layer_dir(layer_id) / 'latest.geojson'
