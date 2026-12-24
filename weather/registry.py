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


@dataclass(frozen=True)
class ArcGisLatest:
    """Source spec: an ArcGIS image service that publishes only its newest product.

    A catalog row names the instant the current product is valid for — that
    is the frame key — and the export endpoint takes no time. Covers both an
    ImageServer filtered to one catalog subset (rain totals) and a MapServer
    whose footprint layer carries the valid time (snow depth). Nothing older
    is ever offered, so a missed product is a permanent gap.

    Attributes:
        service_url: ImageServer / MapServer base URL.
        catalog: Catalog query path under it (``query``, or a MapServer
            footprint layer's ``2/query``).
        where: The catalog filter isolating this layer's row.
        time_field: The catalog date field carrying the frame instant.
        export: Export path under the service (``exportImage`` / ``export``).
        export_params: The export's own params (a mosaic + rendering rule, or
            a layer list), as ``(name, value)`` pairs.
        export_max_h: The service's per-export height cap.
        export_max_w: The service's per-export width cap; None = wide enough
            for the whole master.
    """

    service_url: str
    catalog: str
    where: str
    time_field: str
    export: str
    export_params: tuple[tuple[str, str], ...]
    export_max_h: int
    export_max_w: int | None = None


@dataclass(frozen=True)
class GribIndexed:
    """Source spec: an open archive of hourly GRIB2 files with ``.idx`` sidecars.

    One file per analysis hour (RTMA in NOAA's open-data bucket); the sidecar
    index gives each message's byte range, so one field is a single ranged
    read instead of the whole file. Frame keys are the hours themselves —
    enumerable without a request — and the archive reaches back years, so an
    off-grid gap is refilled once a link returns.

    Attributes:
        bucket_url: The archive's base URL.
        path: ``strftime`` pattern of a cycle's file under it (the frame's
            UTC hour is formatted in).
        message: The index name of the field to read (``"VAR:LEVEL"``).
        convert: How the field's native value becomes the layer scale's unit
            — a key of ``weather.drivers.CONVERSIONS``.
    """

    bucket_url: str
    path: str
    message: str
    convert: str


@dataclass(frozen=True)
class GribIssuance:
    """Source spec: GRIB2 files replaced in place at every forecast issuance.

    Together the files hold the whole forecast — one message per valid time
    — and have no index, so each comes whole. A layer on this source is not
    a rolling archive but **the latest issuance**: each fetch rewrites every
    frame (keyed by valid time) and drops what the new issuance no longer
    carries. The files are replaced on their own schedules, so a change to
    any one refetches them all and the frames on disk stay one consistent
    set. Its ``retention`` is how long a frame is kept after its valid time
    has passed (the hours an off-grid van still leans on the last forecast).

    Attributes:
        urls: The files' URLs, nearest valid times first. A valid time two
            files carry is drawn from the first listed.
        convert: How the field's native value becomes the layer scale's unit
            — a key of ``weather.drivers.CONVERSIONS``.
        poll_every: How often to look for a new issuance (a ``HEAD``; the
            file is only downloaded when its ``Last-Modified`` changed).
    """

    urls: tuple[str, ...]
    convert: str
    poll_every: timedelta


#: Every source kind a raster layer can name. Grows by one spec (and one
#: driver) per new upstream kind.
SourceSpec = ImageServerTime | ArcGisLatest | GribIndexed | GribIssuance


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
        keep_empty: Archive a captured frame that carries no data as an empty
            frame, so "nothing there" (no rain, no snow) is told apart from
            "not captured" and is not re-fetched every run. Off for radar,
            where an all-empty CONUS frame means a bad upstream product.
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
    keep_empty: bool = False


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

#: NWS MRMS multi-sensor precipitation estimate (QPE) ImageServer: one raster
#: per region × accumulation period, replaced hourly — the latest only.
QPE_SERVICE_URL = (
    'https://mapservices.weather.noaa.gov/raster/rest/services/obs/mrms_qpe/ImageServer'
)

#: The service's 24 precipitation class colors, lightest to heaviest. Every
#: accumulation period draws with these; only the class bounds differ.
_RAIN_COLORS = (
    '#00ecec', '#00c8f0', '#00a0ff', '#003cff', '#00ff00', '#00dc00', '#00be00', '#008d00',
    '#ffff00', '#f0d200', '#e7b400', '#c87800', '#ffa0a0', '#ff3c3c', '#e60000', '#b40000',
    '#fa00ff', '#d900d9', '#a400a4', '#780078', '#ffffff', '#c0c0ff', '#c0ffff', '#ffffc0',
)  # fmt: skip

#: Lower bound (inches) of each class, per accumulation period in hours — the
#: service's ``rft_<n>hr`` renderers, read from its ``/legend``.
_RAIN_BOUNDS: dict[int, tuple[float, ...]] = {
    1: (0.01, 0.05, 0.10, 0.15, 0.20, 0.40, 0.60, 0.80, 1.00, 1.25, 1.50, 1.75,
        2.00, 2.50, 3.00, 3.50, 4.00, 4.50, 5.00, 5.50, 6.00, 6.50, 7.00, 8.00),
    24: (0.01, 0.05, 0.10, 0.25, 0.50, 0.75, 1.00, 1.50, 2.00, 2.50, 3.00, 4.00,
         5.00, 6.00, 7.00, 8.00, 9.00, 10.0, 12.0, 14.0, 16.0, 18.0, 20.0, 24.0),
    72: (0.01, 0.10, 0.25, 0.50, 1.00, 1.50, 2.00, 3.00, 4.00, 5.00, 6.00, 7.00,
         8.00, 10.0, 12.0, 14.0, 16.0, 18.0, 20.0, 24.0, 28.0, 32.0, 36.0, 40.0),
}  # fmt: skip


def _rain_totals(hours: int, publish_lag: timedelta) -> RasterLayer:
    """The rain-totals layer for one accumulation period.

    Each period is its own archive: a frame is "the total over the ``hours``
    ending at the frame instant". The period is a layer *option* on the
    frontend (one row, a picker), not a clock.

    Args:
        hours: The accumulation period (a key of ``_RAIN_BOUNDS``).
        publish_lag: How long after the hour this period's raster lands.
    """
    return RasterLayer(
        id=f'rain_{hours}h',
        label=f'Rain totals ({hours} h)',
        source=ArcGisLatest(
            service_url=QPE_SERVICE_URL,
            catalog='query',
            where=f"idp_subset='conus_QPE_{hours:02d}H'",
            time_field='idp_validendtime',
            export='exportImage',
            export_params=(
                (
                    'mosaicRule',
                    '{"mosaicMethod":"esriMosaicAttribute",'
                    f'"where":"idp_subset=\'conus_QPE_{hours:02d}H\'"}}',
                ),
                ('renderingRule', f'{{"rasterFunction":"rft_{hours}hr"}}'),
            ),
            export_max_h=4100,
        ),
        lon_bounds=RADAR.lon_bounds,
        lat_bounds=RADAR.lat_bounds,
        min_zoom=2,
        max_zoom=8,
        cadence=timedelta(hours=1),
        # A total "ending at t" answers for the hour after it, plus the lag
        # before its successor lands.
        max_age=timedelta(minutes=100),
        retention=RETENTION,
        attribution='NOAA/NWS MRMS QPE',
        publish_lag=publish_lag,
        legend=tuple(
            LegendStop(label=f'{bound:g}″', color=color)
            for bound, color in zip(_RAIN_BOUNDS[hours], _RAIN_COLORS, strict=True)
        ),
        keep_empty=True,
    )


#: The three accumulation periods kept. Longer periods land later after the
#: hour (measured: ~7 / ~20 / ~27 min).
RAIN_1H = _rain_totals(1, timedelta(minutes=8))
RAIN_24H = _rain_totals(24, timedelta(minutes=20))
RAIN_72H = _rain_totals(72, timedelta(minutes=28))

#: NOHRSC national snow analysis: modeled snow depth on the ground, one
#: product a day (valid 12Z, published ~18Z), ~1 km — the latest only.
SNOW = RasterLayer(
    id='snow',
    label='Snow depth',
    source=ArcGisLatest(
        service_url=(
            'https://mapservices.weather.noaa.gov/raster/rest/services/'
            'snow/NOHRSC_Snow_Analysis/MapServer'
        ),
        catalog='2/query',
        where='1=1',
        time_field='idp_validtime',
        export='export',
        export_params=(('layers', 'show:3'),),
        export_max_h=4096,
        export_max_w=4096,
    ),
    lon_bounds=RADAR.lon_bounds,
    lat_bounds=RADAR.lat_bounds,
    min_zoom=2,
    max_zoom=7,
    cadence=timedelta(days=1),
    # Snow on the ground holds: yesterday's analysis still answers for today.
    max_age=timedelta(hours=48),
    retention=RETENTION,
    attribution='NOAA/NWS NOHRSC snow analysis',
    publish_lag=timedelta(hours=6),
    legend=tuple(
        LegendStop(label=f'{bound:g}″', color=color)
        for bound, color in (
            (0.39, '#abc1bf'),
            (2.0, '#66c1c4'),
            (3.9, '#63a9cb'),
            (9.8, '#5079c8'),
            (20, '#3c3fc2'),
            (39, '#5720c3'),
            (59, '#7d01bb'),
            (98, '#b404b1'),
            (197, '#a91377'),
            (295, '#992b50'),
            (394, '#8b4545'),
        )  # fmt: skip
    ),
    keep_empty=True,
)

#: Observed 2 m air temperature: the RTMA 2.5 km hourly analysis, read as
#: GRIB2 and rendered here onto the shared °F ramp. The bbox is the whole RTMA
#: grid (kept uncropped); native resolution ≈ z6.
TEMP = RasterLayer(
    id='temp',
    label='Temperature',
    source=GribIndexed(
        bucket_url='https://noaa-rtma-pds.s3.amazonaws.com',
        path='rtma2p5.%Y%m%d/rtma2p5.t%Hz.2dvaranl_ndfd.grb2_wexp',
        message='TMP:2 m above ground',
        convert='kelvin_to_fahrenheit',
    ),
    lon_bounds=(-138.4, -59.0),
    lat_bounds=(19.2, 57.1),
    min_zoom=2,
    max_zoom=6,
    cadence=timedelta(hours=1),
    # An hourly analysis answers until the next one, plus the wait for it.
    max_age=timedelta(minutes=110),
    retention=RETENTION,
    attribution='NOAA/NWS RTMA',
    publish_lag=timedelta(minutes=45),
    # ~6 MB and ~2 CPU-seconds per frame on the Pi: two days of frames is
    # ~1.6 min of a 5-minute tick, so a month's backfill (720 frames) takes
    # about 75 minutes of ticks and an off-grid gap refills within a few.
    frames_per_run=48,
    scale=TEMPERATURE_SCALE,
)

#: Forecast 2 m air temperature: the NDFD CONUS grid's seven days (hourly
#: through the first day and a half, 3-hourly to the end of day three,
#: 6-hourly to day seven — two files), read as GRIB2 onto the same °F ramp as
#: the observed layer — the frontend draws the two as one (observed left of
#: now, forecast right). Values exist over land and coastal waters only.
TEMP_FCST = RasterLayer(
    id='temp_fcst',
    label='Temperature forecast',
    source=GribIssuance(
        urls=(
            'https://tgftp.nws.noaa.gov/SL.us008001/ST.opnl/DF.gr2/DC.ndfd/'
            'AR.conus/VP.001-003/ds.temp.bin',
            'https://tgftp.nws.noaa.gov/SL.us008001/ST.opnl/DF.gr2/DC.ndfd/'
            'AR.conus/VP.004-007/ds.temp.bin',
        ),
        convert='kelvin_to_fahrenheit',
        # One issuance is ~66 MB (50 + 16): three-hourly is ~530 MB a day.
        poll_every=timedelta(hours=3),
    ),
    lon_bounds=(-130.2, -60.8),
    lat_bounds=(20.1, 52.9),
    min_zoom=2,
    max_zoom=6,
    cadence=timedelta(hours=1),
    # The far end of the forecast is 6-hourly: a frame answers until the next.
    max_age=timedelta(minutes=370),
    retention=timedelta(hours=6),
    attribution='NOAA/NWS NDFD',
    scale=TEMPERATURE_SCALE,
)

#: Registry of raster layers, keyed by id, in bottom-to-top draw order. Grows
#: per plans/data-layers-plan.md.
RASTER_LAYERS: dict[str, RasterLayer] = {
    layer.id: layer for layer in (SNOW, RAIN_1H, RAIN_24H, RAIN_72H, TEMP, TEMP_FCST, RADAR)
}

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
