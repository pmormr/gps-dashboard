# Weather tier

National weather layers captured **while online** into a local archive and played
back **offline**: radar, rain totals, snow depth, observed + forecast temperature
(rasters) and watches/warnings (vector). A frame is worthless minutes to hours
after it is valid, so nothing can be pre-cached before a trip — the archive is
built by continuous capture and its completeness equals the van's connectivity.
Same tier shape as drone media / radio audio: ephemeral, **outside the backup
path**. Not a breach of the Offline Constraint: only *filling* the archive needs
a link, and off-grid every source degrades to a clean no-op.

This file owns capture, storage, delivery and the sources. How layers are drawn
— the layer registry, the time window + playhead, frame decks — is in
`frontend.md` (*Data layers*, *Time axes + playhead*, *Frame layers*), which also
holds the layer-system and time-model decisions (L1–L4, L11, T1–T9).

## Layers

`weather/registry.py` is the inventory — bounds, zooms, clocks and the source of
every layer. `RASTER_LAYERS` order is bottom-to-top draw order.

| id | What | Source kind | Frames | Kept | Measured |
|---|---|---|---|---|---|
| `radar` | MRMS base reflectivity | `ImageServerTime` | ~7 min | 30 d | ~6 MB/frame → ~35 GB |
| `rain_1h` / `rain_24h` / `rain_72h` | MRMS QPE totals ending at the frame | `ArcGisLatest` | hourly | 30 d | 2.6 / 6.0 / 7.1 MB → ~11 GB |
| `snow` | NOHRSC snow depth on the ground | `ArcGisLatest` | daily (12Z) | 30 d | 1.7 MB → ~50 MB |
| `temp` | RTMA 2 m temperature (observed) | `GribIndexed` | hourly | 30 d | ~1.8 MB → ~1.3 GB |
| `temp_fcst` | NDFD 2 m temperature, days 1–7 | `GribIssuance` | 64 per issuance | latest issuance, 6 h past valid | ~58 MB per issuance |
| `warnings` | NWS active alerts (vector) | GeoJSON | every tick | snapshot + 30 d history | ~4.4 MB per ~1 000 alerts |

Every raster layer is CONUS-only (AK/HI excluded). Server-colored layers (radar,
rain, snow) store PNG8 tiles of the service's own colors; value-index layers
(`temp`, `temp_fcst`) store the value itself (see *GRIB path*).

## Capture

`tools/fetch_weather.py` is a timer-driven oneshot (`weather-fetch.timer`, every
5 min — the fastest layer's pace; niced, so more layers stretch the tick, not
the Pi). Adding a layer is a registry entry; adding an upstream *kind* is a
source spec in `registry.py` plus a driver in `weather/drivers.py`.

`fetch_layer` is the one loop for rolling archives: due-gate → reachability
preflight → prune → diff against disk → capture newest-first up to
`frames_per_run` → `archive.pack_frame` (one PMTiles per frame, named by its
epoch-ms instant, written atomically, chmod 644).

- **Two due-gates.** A source that lists its frames offline (`lists_offline` —
  RTMA's hours) is gated on the diff itself, which is what refills an off-grid
  hole. Any other is gated on `newest + cadence + publish_lag`. Either way an
  idle tick makes no request.
- **Prune runs only after the preflight** — off-grid nothing is pruned, so the
  last frames stay.
- **Failures are per frame.** A failed export or decode skips that frame and the
  next tick retries it; a late RTMA cycle logs `not published yet`, not `FAILED`.
- **`keep_empty`** (rain, snow) archives a frame with no data as an empty frame,
  so "no rain anywhere" is neither re-polled every tick nor shown as "not
  captured". Off for radar, where an all-empty CONUS frame is a bad product.
- **A latest-only source can roll mid-capture.** `ArcGisLatest` exports carry no
  time, so the catalog is re-read after the export and the frame discarded if
  upstream replaced it in between (unit-tested; not yet seen on the Pi).

`fetch_issuance` is the forecast loop (`GribIssuance`): a `HEAD` per file at most
every `poll_every` (3 h); when any file's `Last-Modified` changed, **all** files
are downloaded and every frame rewritten by valid time (the first-listed file
wins a valid time two carry), then frames the new issuance no longer carries and
those more than `retention` past valid are dropped. A failed attempt still counts
as a check — a bad file costs one download per poll, not one per tick.
Bookkeeping is `<archive>/temp_fcst/issuance.json`.

Vector capture overwrites the latest snapshot and folds it into the alert
history (below); a history failure never costs the snapshot.

## Sources (verified live)

No keys anywhere. `mapservices.weather.noaa.gov` and `api.weather.gov` get the
contact-email User-Agent (`weather/source.py`); the GRIB hosts ask for no
contact and get the repo-URL one (`REPO_USER_AGENT`).

- **Radar** — the `radar_base_reflectivity_time` ImageServer (Web Mercator
  native, 565 m/px ≈ z8). Enumerate with the REST catalog `query` filtered to
  `idp_subset='CONUS'` — one raster per cycle; the frame key is its
  `idp_validtime`, which is also `exportImage`'s `time`. Export cap is
  15000×4100, so the z8-tile-snapped master (11008×5888) is two abutting
  vertical strips. Upstream holds only the last ~2–4 h: an off-grid gap is a
  permanent hole.
  - Eliminated: the service `timeExtent` and the WMS time dimension (neither
    lists frames); WMS as the fetch path; bucketing raster timestamps (the ~40 s
    "pairs" are regional subsets, not a CONUS split).
- **Rain totals** — the MRMS QPE ImageServer holds one row per subset, the
  latest hour only: no backfill. Frame key = `idp_validendtime`. `exportImage`
  with a `mosaicRule` on the subset plus the matching `renderingRule`
  (`rft_1hr`…`rft_72hr`). Periods land ~7 / ~20 / ~27 min after the hour.
- **Snow depth** — the NOHRSC MapServer: footprint layer 2 carries the valid
  time, `export` with `layers=show:3`. 4096 px cap on **both** axes, so the z7
  master splits horizontally too. Valid 12Z, lands ~18Z.
- **Temperature (observed)** — RTMA 2.5 km in the `noaa-rtma-pds` bucket: one
  file per hour with an `.idx` sidecar, so the one `TMP:2 m` message is a single
  ranged read (~6 MB of an 84 MB file). Published ~45 min after the hour. The
  bucket reaches back years, so the archive is rebuildable.
- **Temperature (forecast)** — NDFD `ds.temp.bin` on `tgftp.nws.noaa.gov`, two
  files replaced on their own schedules: `VP.001-003` (48 frames: hourly, then
  3-hourly to day 3, ~50 MB) and `VP.004-007` (16 frames, 6-hourly to day 7,
  ~16 MB). No index — each comes whole. ~49 % of the grid is missing (land +
  coastal waters only). ~530 MB a day at the 3 h poll.
- **Warnings** — `api.weather.gov/alerts/active`. Zone-only alerts have null
  geometry and cannot draw; storm-based polygons do.

Eliminated for temperature: a ready-made map service (none serves RTMA; the
`NDFD_temp` service is forecast-only and server-colored), and the forecast WMS
(server colors would break one-ramp-both-sides).

## GRIB path

`weather/grib.py` + `lambert.py` + `valuetiles.py` — a pure-Python GRIB2 reader,
no dependency (L12). It reads the two packings in play: simple (template 5.0,
RTMA) and complex with second-order spatial differencing (template 5.3, NDFD —
primary missing values, **boustrophedon row order**, scan flag `0x10`), both on
a spherical Lambert-conformal grid.

- **The palette index is the value.** A value-index tile is a PNG8 where
  index = value + `scale.offset` (temperature: °F + 61, whole degrees) and index
  0 = no data. One encode serves the colors, the legend and tap-for-value, and a
  ramp change is a palette rewrite. `pack_frame` writes such a tile as-is —
  quantizing it would destroy the data.
- **Trap: build the pyramid from a box-reduced source grid per zoom**, not by
  reducing the warped master — averaging palette indices across the no-data
  edge paints a false cold fringe.
- **The unit tests cannot catch a shared misreading** — they run on synthetic
  messages built from the same reading of the templates (`tests/grib_encoder.py`;
  a real message is 1–6 MB). `tools/grib_validate.py` is the check against the
  real thing: RTMA terrain at known lake/sea elevations, both NDFD files against
  api.weather.gov's gridpoint forecast. Run it online after touching the reader.
- Eliminated: `gdal-bin` (35 packages, drags numpy, a subprocess seam tests
  can't exercise) — the fallback if a field ever needs a packing not worth
  owning (JPEG2000, 5.40); `wgrib2` (not packaged); `eccodes`/`cfgrib` (decode
  only, pull numpy/xarray); Terrarium-style value tiles + `color-relief`.

## Alert history

`weather/alerts.py` — a rolling store in a **sidecar SQLite**
(`<archive>/warnings/history.db`), off the main DB and the backup path. Every
fetch upserts by alert id; an alert that leaves the feed before its `expires`
gets a `removed_at`, so its drawn interval is `sent … min(ends/expires,
removed_at)`.

- An alert starts when **sent**, not at `onset` — it is on the public map at once.
- An early-removed alert ends at the last fetch that carried it, so an off-grid
  gap understates one that outlived the gap.
- The history route returns polygon alerts only; the store keeps every alert
  verbatim. Not rebuildable past upstream's ~7 days.

## Delivery

Routes are in `api/routes/weather.py`: `/api/weather/layers` (the registry as
served — clocks, legend / scale, archive counts; the frontend carries no copy),
`/api/weather/<layer>/frames` (`start`/`end` or trailing `window`),
`…/value` (tap-for-value, read from the archived frame), `…/geojson` (latest
snapshot), `…/history` (alerts overlapping a span), and
`/tiles/weather/<layer>/<ts>.pmtiles`.

- **nginx direct-serves the frame archives** (`deploy/gps-dashboard.nginx.conf`):
  a pan or zoom is a burst of hundreds of range reads that would starve
  waitress. The Flask route is the dev path. Frames must be world-readable —
  `pack_frame` chmods them.
- **`GPS_WEATHER_ARCHIVE_DIR` must agree** between `weather-fetch.service` (the
  writer) and `gps-dashboard.service` (the reader), or the app serves an empty
  archive.
- **Health is the `/data` drill-in**, not a status endpoint: one read-only chunk
  per raster layer and per history, generated from the registry
  (`updater/chunks.py`). On the Pi, `journalctl -u weather-fetch` shows each
  tick's `upstream= on-disk= missing=` line per layer.
- `weather-fetch.timer` is enabled-gated: the deploy hook re-enables it only
  when already enabled.

Measured on the Pi (CM5): an observed temperature frame ~2 s of CPU, a 3-day
forecast issuance ~1 min 55 s, a radar tick ~5 s; a full month of temperature
backfills in ~75 min of ticks.

## Decisions

Code anchors to these numbers.

- **L5 — Temperature history is RTMA, self-rendered** from GRIB2 onto our own
  ramp. Rejected: archiving the forecast service's hour-zero frame.
- **L6 — Snow is NOHRSC depth on the ground**, captured daily.
- **L8 — Temperature history keeps a month**, rebuildable from the bucket.
- **L12 — No GRIB dependency.**
- **L13 — Thirty days of retention for every weather layer** unless its entry
  argues otherwise (`registry.RETENTION`); the forecast keeps its latest
  issuance instead.

## Known limits

- A forecast row's clock is the wider of its two archives' (`frontend.md`,
  *Frame layers*): with the forecast's 370 min max age, a hole shorter than
  that in *observed* temperature draws the older frame instead of reading as a
  gap. Holes refill once a link returns.
- Live and scrubbed warning counts differ: live counts zone-only alerts, the
  history is polygons only.
- Radar has no legend — its service exposes no class legend.
- Not yet observed on the Pi: a rain product replaced mid-capture, and a second
  forecast issuance replacing the first (both unit-tested).
- Chrome is the only browser target (laptop and phone); Safari is untested.

## Roadmap

No plan file is open. Candidates in rough order of value; the service names
were checked live (2026-07-28 / 2026-12-22) and need no key. Two hosts cover
them: the `mapservices.weather.noaa.gov` ArcGIS instances (existing drivers)
and nowcoast GeoServer WMS (`https://nowcoast.noaa.gov/geoserver/ows` — one new
`wms` source kind).

- **Other forecast fields** on the issuance path — wind / gust, PoP, QPF, snow
  amount, sky (the same NDFD directories as `ds.temp.bin`). Each needs a
  `ValueScale` and a conversion; forecast rain joins the `rain` row the way
  temperature's does.
- **GOES cloud cover** — nowcoast `satellite:goes_visible_imagery` (0.5 km,
  5 min, daytime) + `satellite:goes_longwave_imagery` (2 km IR, night).
- **Lightning strike density** — nowcoast
  `lightning_detection:ldn_lightning_strike_density`. Density is the free
  form; raw strike points are licensed.
- **Local storm reports** — `vector/…/obs/nws_local_storm_reports`; vector, on
  the warnings pattern.
- **SPC convective + fire-weather outlooks** — `outlooks/SPC_wx_outlks`
  (FeatureServer → GeoJSON) + `fire_weather/SPC_firewx`.
- **Smoke / dust / air quality** — `raster/…/air_quality/ndgd_*` ImageServers.
- **Fire detections / perimeters** — NIFC / WFIGS public FeatureServers (a
  different host, plain GeoJSON query).
- **Flash-flood guidance** — `raster/…/precip/rfc_gridded_ffg`.
- **Outlook tier** — WPC fronts + national forecast chart
  (`outlooks/natl_fcst_wx_chart`), WPC QPF + winter-precip probabilities, CPC
  6–10 / 8–14-day and drought outlooks.
- **Tropical track + cone** — the `tropical` ArcGIS instance, or nowcoast
  `tropical_cyclones:*`.

Deferred, each a known gap rather than a candidate layer:

- **Zone-only alerts do not draw** — they carry no geometry; drawing them needs
  the NWS zone shapes joined in.
- **Per-frame max age for a merged row** — closes the first known limit above.
- **A van-centered higher-resolution capture** beside the national mosaic —
  only if state-level detail from the national frames disappoints.

Dead ends, so they are not re-surveyed: the mapservices NDFD folder holds only
`NDFD_temp`; nowcoast has no air-temperature or precipitation layers; Iowa
Mesonet's OGC services carry MRMS precip, GOES and NEXRAD but no temperature;
`opengeo.ncep.noaa.gov`'s `conus_bref_qcd` WMS is a radar alternative, unused.
