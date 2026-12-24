# Data layers plan — one layer system, one panel, one time window + playhead

**Status:** P0–P3 and P4.1–P4.6 **deployed 2026-12-23** (main `e0ee05b0`
plus a docs-only handoff commit, both remotes). Left: the rest of P4 (the
7-day forecast file, the other forecast fields) and P5. See *Where we are*.
Unifies every map overlay (GPS track, phone, drone,
places, radar, warnings, new weather layers) behind one frontend registry and
one **Data layers** panel — the move the shared map engine made for maps — and
grows the weather tier (rain totals, snow depth, temperature history,
forecast). Weather capture detail stays in `plans/weather-plan.md`; this plan
owns the layer system, the time model, and the new layer list.

## Where we are (handoff, 2026-12-23)

**Live on the Pi (P0–P2):** the layer registry + unified Data layers panel
with per-view enabled sets and cameras; the time-window playhead, keyed raster
decks and Weather-as-preset; the frames route's `start`/`end`; the
truncated-range-read fix. Frontend state and traps are in
`.claude/modules/frontend.md` (*Data layers*, *Time axes + playhead*, *Frame
layers*).

**Live since the P3 push** — the backend as it now stands:
- `weather/registry.py` — a `RasterLayer` is a common core (bounds, zooms,
  `cadence` / `max_age` / `retention` as durations, `publish_lag`,
  `frames_per_run`, optional `scale` + `legend`) naming a **source spec**;
  `weather/drivers.py` holds one driver per spec kind (`reachable` /
  `list_frames` / `render`). `tools/fetch_weather.fetch_layer` is the one
  capture loop: due-gate → preflight → prune → diff → capture ≤ cap → pack.
  Only `ImageServerTime` (radar) exists.
- `weather/grib.py` + `lambert.py` + `valuetiles.py` — GRIB2 message →
  one palette index per point → Mercator pyramid of `P`-mode tiles;
  `archive.pack_frame` writes a paletted tile as-is. `TEMPERATURE_SCALE` is
  the shared °F ramp. `tools/grib_validate.py` is the online check.
- `weather/alerts.py` — the rolling alert history (sidecar SQLite,
  `<archive>/warnings/history.db`), fed by every warnings fetch.
- Routes: `/api/weather/layers` (registry metadata), `/api/weather/<layer>/history`
  (alerts overlapping a span). `/data` gets a chunk per raster layer and per
  history, generated from the registry.
- Frontend: frame-layer clocks are served (`layerMeta`), warnings follow the
  playhead off live.

**Verified:** Python 1398 + frontend 328 green, ruff + mypy clean. Radar
through the driver seam vs the pre-refactor code on the same live frame:
identical tiles and metadata. `grib_validate` live: RTMA terrain at six
landmarks inside tolerance, NDFD exact against api.weather.gov at 5 cities ×
3 hours, a rendered forecast frame with clean coastlines. Headless Chromium
against a local backend with a seeded archive: radar resolves through the
served clock; scrubbing and playback draw the alerts of each instant; parking
returns to the live snapshot. On the Pi after the push: services up, the
first tick folded 986 alerts into the new store, `/api/weather/layers` and
`…/warnings/history` answering, `/data` showing both weather rows; radar now
prunes at 30 d (709 GB free on the NVMe — room for the ~35 GB a month of
radar takes at today's ~6 MB/frame). **Not verified:** anything on a phone or
in Safari (P0 c and the P1/P2 on-device checks are still open); the Pi-side
timing of the GRIB path (P0 measured 2.4 s/frame with the spike code —
re-measure with `grib_validate` on the Pi).

**Layers live on the Pi (P4.1–P4.6):** `snow`, `rain_1h` / `rain_24h` /
`rain_72h`, `temp` (observed, backfilling its month — 48 frames per
5-minute tick since 2026-12-24 ~00:15Z, ~75 min for the rest), `temp_fcst` (the latest 3-day NDFD
issuance, checked every 3 h). Per-layer detail is in *P4 breakdown*.

**Watching the capture:** `/data` (Diagnostics → Data) has a row per archive
with its frame count and span; on the Pi,
`journalctl -u weather-fetch -n 40 --no-pager` shows each tick's
`[temp] upstream=… on-disk=… missing=…` line, and
`ls /mnt/nvme/cache/weather/temp | wc -l` counts frames (a full month is
~719). `GET /api/weather/layers` carries the same counts.

**Next session — what is left:**
- **P4, remaining:** the days 4–7 forecast file (`VP.004-007/ds.temp.bin`,
  16 MB — a second `GribIssuance` whose frames join `temp_fcst`'s, plus a
  7 d reach chip), then the other forecast fields (wind / gust, PoP, QPF,
  snow amount, sky — each needs a `ValueScale` and a conversion; L10).
- **Measured on the Pi (2026-12-23):** an observed temperature frame costs
  ~2 s of CPU; the first forecast issuance wrote its 48 frames (44 MB) in
  ~1 min 55 s of CPU, every 3 h at most.
- **Open checks:** nothing has been looked at on a phone or in Safari (P0 c,
  and every P1–P4 on-device check); an hour roll-over for the rain layers'
  "replaced during capture" refusal; a second forecast issuance replacing
  the first (superseded-frame cleanup is unit-tested only).
- **Known rough edges:** a seam crossing (last observed → first forecast
  frame) that was not primed can blank for a moment; the newest RTMA cycle
  logs `FAILED: cycle not published` on ticks where it is late; live vs
  scrubbed warning counts differ (zone-only alerts counted live only);
  radar has no legend (its service exposes no class legend).

**Then P5** (fold landed state into a `weather.md` module, trim
`weather-plan.md` — it still describes the pre-P3 `RasterLayer` and a
keep-latest-only vector layer).

**How to verify without deploying** (two recipes):
- *Frontend against the Pi's live API:* `VITE_API_TARGET=http://192.168.42.178
  npx vite --port 5199` in `web/`, driven with `playwright-cli`. The proxy
  serves the *deployed* API, so a backend change is only exercised after a
  push.
- *Frontend + backend, local:* seed a scratch archive (a few
  `fetch_layer(RADAR, limit=N, force=True)` frames plus one `alerts.ingest` of
  a saved `/alerts/active` reply), run
  `GPS_BIND_PORT=8011 GPS_WEATHER_ARCHIVE_DIR=<dir> uv run python -m api.app`,
  and point Vite at it. `/tiles/terrain.pmtiles` 404s locally — expected.
- SPA navigation from `eval`: `history.pushState({}, '', '/weather');
  dispatchEvent(new PopStateEvent('popstate'))`. `window.__vanos.map` exposes
  `getCamera()`, `getDeckShownFrame('radar')` and `deckSwapPending()`.
  `playwright-cli` element refs change after a navigation (`e65` → `f1e65`).

## Decisions (locked unless new facts)

- **L1 — One registry, per-view layer sets.** A single frontend layer registry
  describes every layer (render kind, time model, fetch driver, controls,
  legend, z-slot). *Which layers are on* is per view, not engine-wide: each map
  route keeps its own enabled set (and camera), so popping to Weather and back
  leaves Map/Drive as they were.
- **L2 — Weather is a preset tab.** `/weather` stays as a shortcut: the same
  engine + panel with the weather layers on and the weather clock as its dock.
  Supersedes weather-plan locked decision 2 ("a separate view, not a toggle on
  the main map") — weather layers become toggleable on Map and Drive too.
- **L3 — No cap on animated rasters.** Any number may be enabled; heavy
  selections load slowly, never skip. The hold-don't-skip gate generalizes: the
  clock advances only when every enabled animated layer's frame has landed.
- **L4 — Re-key the radar deck, don't rewrite it.** The swap machinery
  (double-buffer, per-frame drain counters, lookahead, the `isSourceLoaded`
  and delayed-warm traps in weather-plan) moves to a deck keyed by layer id
  with its behavior intact.
- **L5 — Temperature history = RTMA, self-rendered.** Download the observed
  analysis as GRIB2 and render our own tiles/ramp (user call 2026-12-22;
  reverses the 2026-07-28 elimination, which stood on "no ready-made map
  service" — still true, re-verified). Rejected alternative: archiving NDFD's
  hour-zero frame from the map service (forecast-not-observation, 3-hourly,
  server colors). Decoded by our own pure-Python GRIB2 reader — no new
  dependency (P0 results).
- **L6 — Snow = NOHRSC snow depth, on the ground**, captured daily, long
  retention (a season of daily frames is small).
- **L7 — Rail/waterway emphasis is deferred** (frontend.md Deferred) — likely a
  style-only overlay row once the panel exists.
- **L8 — Temperature history keeps a month** (user call 2026-12-23, down
  from the first draft's year). Hourly → ~720 frames, ~1.5 GB at the
  measured ~2 MB/frame. The upstream bucket backfills (P0), so the archive is
  rebuildable and stays outside the backup path.
- **L9 — Radar retention returns to 14 days** (from the 24 h cut of
  2026-09-01: the playhead inside Map's window gives older radar a use).
  **Landed 2026-12-23** (registry `retention_days=14`), ahead of P2 so the
  archive is already filling when the playhead arrives. Order ~8 GB at the
  PNG8 frame size (~2.7 MB × ~205 frames/day).
- **L10 — Forecast starts with temperature**; wind/precip/snow/sky follow.
- **L11 — Drive is passive on Map's set** (user call 2026-12-23). No Data
  layers button on Drive's rail and no set of its own: it shows what Map
  painted under the follow camera, and the layer sync only clears what Map
  has off. Detailed looks happen on Map or Trends.
- **L12 — No GRIB dependency** (locked 2026-12-23). The approved dependency
  went unused: both packings in play decode in pure Python (P0 results);
  `gdal-bin` is the fallback if a later field needs a packing not worth
  owning.

- **L13 — Thirty days of retention for every weather layer** (user call
  2026-12-23): radar, temperature, the alert store, and each P4 layer unless
  its entry argues otherwise (`registry.RETENTION`). Supersedes L9's 14 d for
  radar — ~35 GB at the ~6 MB/frame the Pi's archive averaged that day.

## Time model (locked 2026-12-22)

**One window, one playhead inside it** (user's framing, adopted over the first
draft's separate weather clock with its own span):

- **Time window** = a *range* — today's Selection. Range layers (track, phone,
  drone) draw everything inside it at once.
- **Playhead** (the animation axis) = an *instant* `t` inside that same
  window. Frame layers (radar, temperature, snow, forecast…) draw the one frame
  that answers "what was/will be true at `t`". Play animates `t` across the
  window; parked, it sits at the window's end (now, when live).

Because the playhead lives inside the window, "the weather when I drove this"
needs no separate linked mode — pick last week's window on Map and scrub.

Rules ("clock" below = the playhead):

- **T1 — Layer time contract.** Every clocked layer exposes its sorted frame
  instants, a nominal cadence, and a `maxAge`. `resolve(t)` = newest frame
  `≤ t` if `t − frame ≤ maxAge`, else nothing. `maxAge` carries the physics:
  radar ~15 min (vanishes in gaps and in the future), temp ~90 min, snow ~48 h
  (holds into tomorrow). Forecast frames resolve by valid time.
- **T2 — Gaps are gaps, and say so** (locked). Scrub/play is strict: a hole in
  the data renders nothing. Three states must read differently — *loading*
  (frame exists, tiles in flight), *no data captured* (an intentional gap:
  coverage-lane hole + an on-map note such as "no radar captured
  14:10–17:30"), and *failed* (frame exists, load errored). Live mode is the
  one exception: each layer shows its newest frame regardless of `maxAge`,
  with an age label — off-grid, stale-but-labelled beats blank.
- **T3 — Observed + forecast are one layer where both exist.** Temperature =
  RTMA left of now, forecast right of now; rain = QPE totals left, forecast
  amounts right. Same ramp both sides (argues for self-rendering forecast
  grids through the L5 GRIB path instead of the server-colored forecast WMS).
- **T4 — Stepping follows a lead layer.** The scrubber is a continuous time
  axis; ‹ › and Play step through the frames of the finest-cadence enabled
  layer; the rest follow via `resolve`. Per-layer coverage lanes on the
  scrubber show holes and the now seam.
- **T5 — Accumulation period is a layer option, not the clock.** Clock picks
  "ending at `t`"; the row's picker picks 1 h / 24 h / 72 h.
- **T6 — The playhead lives in the TimeDock.** Map's dock gains the playhead +
  play/step controls (the timestrip's hover cursor / ghost dot is the seed);
  Weather uses the same dock. Drive has no dock — its playhead is pinned to
  live.
- **T7 — Warnings become clock-aware** via a rolling feature store (dedup by
  alert id, filter `onset ≤ t < expires`) instead of keep-latest.
- **T8 — The window is per view.** `selection` is a
  global singleton today (Map + Trends share it by design). Weather's preset
  needs its own window (trailing 6 h, live) or a visit would either clobber
  Map's window or show radar for last month. Map + Trends keep sharing one;
  Weather holds its own instance of the same store class.
- **T9 — Windows may end after now** (built in P4 with the first forecast
  layer — user call 2026-12-23). Forecast needs
  `to > now`; the store's `last` mode ends at now today. A forecast
  reach (off / 24 h / 3 d / 7 d) that extends the window's right edge when a
  forecast layer is on; window presets stay the existing chips (15 m…30 d).

## Weather layers (sources checked live 2026-12-22)

| Layer | Source | Notes |
|---|---|---|
| Rain totals | MRMS QPE ImageServer (`raster/…/obs/mrms_qpe`), `idp_subset='conus_QPE_{01H…72H}'` | Radar's pipeline; no time dimension — frame key = `idp_filedate`. First new layer (cheapest proof). |
| Snow depth | `raster/…/snow/NOHRSC_Snow_Analysis` MapServer (depth + SWE) | Daily; native SR 4269 → MapServer `export` variant. |
| Temperature (observed) | RTMA 2.5 km GRIB2 (NOMADS / NOAA open-data bucket) | L5. Hourly. Verify whether the bucket allows backfilling off-grid gaps. |
| Forecast | NWS digital forecast WMS `digital.weather.gov/ndfd.conus/wms` (219 layers: temp, wind speed/gust, sky, PoP12, QPF, snow amount, ice) — or the same NDFD grids as GRIB2 through the L5 path | WMS answered; no image pulled, time handling unverified. Keep-latest issuance, "issued N ago" label. |
| Forecast (vector) | `vector/…/precip/wpc_qpf`, `wpc_prob_winter_precip`, SPC outlooks | Existence checked, freshness not. |

Corrections to weather-plan's candidate list: the mapservices hub's NDFD
folder holds **only** `NDFD_temp` (temp / apparent temp / RH 0–24 h, max/min
day 1–3; its service-level `timeExtent` is stale — the footprint catalog's
`idp_issueddate`/`idp_validtime` is the truth). nowcoast has no air-temp or
precip layers. Iowa Mesonet's OGC services carry MRMS precip + GOES + NEXRAD,
no temperature.

## P0 results (2026-12-22) — spikes run, picks locked 2026-12-23

Throwaway scripts against the live sources and the Pi; nothing landed in the
repo.

- **(a) GRIB path — no new dependency.** RTMA 2 m temperature is
  GRIB2 *simple packing* (template 5.0, 13 bit, 0.01 K, no bitmap) on a
  spherical Lambert-conformal grid (2345×1597, 2.54 km, R = 6 371 200 m) —
  identical layout a year back and in July, message size constant. A ~60-line
  pure-Python unpack plus a Pillow `Image.transform(MESH)` warp (16 px cells,
  bilinear) reaches a tile-snapped Web-Mercator master with no GDAL, numpy, or
  eccodes. Georeferencing verified cell-exact against the file's own terrain
  field (Tahoe 1898 m, Salton Sea −69 m, Pikes Peak on the centre cell, Key
  West a one-cell island). Measured: 0.6 s/frame laptop, **2.4 s/frame on the
  Pi** (CM5, nice 19).
  - Eliminated: `gdal-bin` (35 packages / 90 MB on bookworm, drags system
    numpy, needs a matching laptop install and a subprocess + temp-file seam
    the tests can't exercise everywhere) — keep as the fallback if a future
    field uses a packing we don't want to own (JPEG2000 5.40). `wgrib2` is not
    packaged for bookworm. `eccodes`/`cfgrib` decode only — reprojection would
    still be ours — and pull numpy/xarray.
- **RTMA fetch surface.** `noaa-rtma-pds` S3 bucket,
  `rtma2p5.YYYYMMDD/rtma2p5.tHHz.2dvaranl_ndfd.grb2_wexp` + a `.idx` sidecar:
  read the index, byte-range the one `TMP:2 m` message (**6.09 MB**, vs 84 MB
  for the file). Published ~45 min after the hour. **Backfill works**: the
  bucket reaches back to 2013 with indexes, so an off-grid gap is refillable
  and the archive (L8) is rebuildable → stays **outside the backup path**.
  Backfilling the full month costs ~4.4 GB of download and ~30 min of Pi CPU.
- **Tile encoding — PNG8 where the palette index *is* the value**
  (index = °F + 61, 1 °F steps, index 0 = transparent/no data; the palette is
  the ramp). One encode serves colors and tap-for-value (read the index
  server-side), and a ramp change is a palette rewrite, not a re-decode.
  Native resolution ≈ z6. **~1.9–2.1 MB/frame** over the full RTMA domain
  (187 tiles, z2–z6), kept uncropped → ~1.5 GB for the month (L8). Not chosen: Terrarium-style
  value tiles + MapLibre `color-relief` (present in 5.24; larger RGB tiles,
  only buys a client-switchable ramp).
  - Trap for P3/P4: build the pyramid by warping from a box-reduced *source
    grid* per zoom, not by reducing the warped master — averaging palette
    indices across the no-data edge paints a false cold fringe. `render_tile`
    also assumes an RGBA master (`getchannel('A')`).
- **(b) Forecast — GRIB, self-rendered (WMS eliminated).** NDFD
  `ds.temp.bin` from `tgftp.nws.noaa.gov/SL.us008001/ST.opnl/DF.gr2/DC.ndfd/AR.conus/`
  (`VP.001-003` 49 MB / 47 frames: hourly to +37 h, 3-hourly to +67 h;
  `VP.004-007` 16 MB). Same projection family and sphere as RTMA (2145×1377,
  different origin), so the warp is shared — T3's one-ramp-both-sides holds.
  Packing is *complex + 2nd-order spatial differencing* (template 5.3, primary
  missing values, **boustrophedon row order** — scan flag `0x10`); a ~100-line
  pure-Python decoder handles it at 0.37 s/message laptop (~70 s per issuance
  on the Pi, est.). Verified exact against api.weather.gov gridpoint
  temperatures at five cities × three forecast hours. ~49 % of the grid is
  missing (land + coastal waters only). Valid time = reference + forecast
  hour. No index sidecar — the file comes whole; gate the pull on
  `Last-Modified`.
- **(c) Browser cache.** Chromium **does** cache the 206 range reads: a
  reload of `/weather` on the Pi served 54 of 67 reads (826 kB of 873 kB)
  from cache. Safari/WebKit not tested (no engine on the laptop) — an
  on-device check; P2's resident decks don't depend on it.
- **(d) Camera — confirmed, both ways.** Weather opens on whatever camera Map
  or Drive left (Map z11 Colorado → Weather z11 Colorado; Drive z17 → Weather
  z17) and keeps none of its own. Map never inherits — it **refits to the
  track on every remount**, which also discards Map's own pan/zoom. L1's
  camera memory therefore needs save-on-hide/restore-on-show per view *and*
  Map's refit narrowed to "the window changed", not "the view mounted".

## Phases (walk one at a time)

- **P0 — Spikes** ✅ run 2026-12-22 (results above). (a) GRIB path: decoder choice (system `gdal-bin` doing
  decode + reprojection to 3857 vs `eccodes`/`cfgrib` vs `wgrib2`; no numpy in
  the project today), RTMA fetch surface + backfill, tiles-as-colors vs
  value-encoded tiles (own ramp client-side, tap-for-value). (b) Forecast:
  WMS vs GRIB (T3). (c) Browser cache: do range reads of weather frames hit
  the HTTP cache on the phone/laptop browsers actually used (nginx already
  sends 1 y immutable; pmtiles.js uses the default cache except Chrome on
  Windows). (d) Confirm the shared camera leaks between map views today
  (`mapHost.ts` only shows/hides).
- **P1 — Frontend layer registry + unified Data layers panel** ✅ deployed
  2026-12-23, wrapping the
  existing layers unchanged underneath (track, stops, phone, phone-live,
  drone, places, radar, warnings). Per-view enabled sets + camera memory (L1).
  Absorbs frontend.md's "Data-layers continuation" (stops-as-a-layer; trail
  color-by stays deferred).
- **P2 — Playhead + keyed raster deck** ✅ deployed 2026-12-23. Time-based playhead in the TimeDock
  (T1–T6, T8), deck keyed by layer id (L4), decks stay resident while a view is hidden so
  the Weather round-trip is instant, generalized hold-don't-skip (L3). Weather
  tab becomes the preset (L2).
- **P3 — Backend seams** ✅ built 2026-12-23 (not yet pushed). The source-spec
  + driver seam, retention as a duration, due-gating, the GRIB library,
  `/api/weather/layers` metadata, per-layer `/data` chunks, the rolling alert
  store (T7) and clock-aware warnings. The remaining source drivers land with
  their layers.
- **P4 — Layers** ← next, in order: rain totals → snow depth → temperature (RTMA) →
  forecast temperature (L10, with T9's forecast reach), then the other
  forecast fields.
- **P5 — Docs.** Fold landed weather state into `.claude/modules/weather.md`,
  trim `weather-plan.md` (stale "2-week archive" wording, landed P0–P4 build
  log), fix frontend.md's Drive-rail line (`MAP_CHROME` gives Drive
  `['drive','style']`), update CLAUDE.md's weather/frontend paragraphs.

## P1 breakdown (approved 2026-12-23; built 2026-12-23 — detail in frontend.md)

Built as listed, with three departures: **Drive is passive** — it resolves to
Map's enabled set and the sync only clears what Map has off, preserving the
documented "same map, different camera" handoff (its real preset is still an
open L11 question); **legends** stay in Map's top-left cluster via a shared
`LayerLegends` component rather than moving to shell chrome (no other view has
a legend-bearing layer yet); and the warnings layer gained a 5-minute re-read
while on. Open: on-device check on the Pi/phone after deploy.

Seams found reading the code: Map's overlay effects live in `Map.svelte` and
only clear on toggle-off, never on unmount — so the history track and any
enabled phone/drone/places overlay stay painted on the shared engine under
Weather and Drive. The toggles are bespoke booleans on the `layers` store;
Weather's warnings toggle and radar opacity are view-local state.

- **P1.1 — Registry** (`web/src/lib/layerRegistry.ts`, pure, no MapLibre):
  one `LayerDef` per layer — id, label, icon, hint, group, time model
  (`range` / `frame` / `viewport` / `static`), the views that offer it, and
  per-view default. Entries: track, stops, phone, phone-live, drone, places,
  radar, warnings. Fields P2/P3 need (cadence, `maxAge`, legend ramp) are
  added when first read, not now.
- **P1.2 — Per-view enabled sets** on the `layers` store, replacing the
  bespoke booleans + status strings: `enabled[view]` and `status[layer]`.
  Stays session-scoped like today's toggles; the style slice is untouched.
- **P1.3 — One sync driver per layer, run by the shell** (`MapChrome`, which
  already remounts per map route): each driver wraps today's helper
  (`syncPhone`, `syncPhoneLive`, `setDroneEnabled`, `syncPlaces`,
  `loadWarnings`, `showTrack`) as sync-when-on / clear-when-off, so entering
  a view paints exactly its set. Removes the overlay effects from
  `Map.svelte`. This is what makes L1 true and closes the leak above.
- **P1.4 — Track and stops as rows.** Track off = `clearTrack`; stops gets a
  small façade setter (visibility on `stop-circle`). Both default on for Map.
- **P1.5 — Unified panel.** `DataLayers.svelte` renders from the registry
  (grouped rows: toggle, hint, status, optional controls — places keeps its
  category chips + density, radar gets its opacity slider, warnings its
  count). Weather's rail gains the Data layers button; Drive's does not
  (L11). Warnings become available on Map now (keep-latest needs no clock);
  radar stays Weather-only until P2's playhead exists. Weather's scrubber,
  play, speed and window chips stay in the view until P2.
- **P1.6 — Legends from the registry**: the drone/phone legend chips move
  out of `Map.svelte` to shell chrome, shown wherever the layer is on.
- **P1.7 — Camera memory** (P0 d): `mapHost` saves the camera per route on
  hide and restores it on show; Map's trail refit is consumed once per window
  fetch instead of firing on every remount; Weather's first visit opens on a
  CONUS fit; Drive is exempt (its follow loop owns the camera) and loses its
  flat-north-up handback hack.
- **P1 calls (user, 2026-12-23):** warnings on Map now / radar on Map waits
  for P2; Weather's first visit = CONUS fit; enabled sets stay
  session-scoped; playback chrome stays in the Weather view until P2.
- **P1.8 — Tests, docs, build.** Vitest over the registry, the store and the
  camera-memory logic; `frontend.md` updated in place; `static/dist/` rebuilt
  and committed with the code.

## P2 breakdown (approved 2026-12-23)

**Built 2026-12-23** — current state and traps are in frontend.md (*Time
axes + playhead*, *Frame layers*). Departures from the list below: the
playhead bar is its own scrub track under the strip rather than a marker on
the strip (the strip's drag is already zoom); the Weather dock has no density
strip, so its window is changed by the picker and nav buttons only; "failed"
means the frame-index fetch failed — a single tile that fails to load is not
surfaced; and the on-map gap note is the playhead bar's per-layer chip ("none
captured 2:10–5:30 PM"), not a separate overlay. Playback re-verified through
the new clock: 256 swaps over five loops at 4×, zero skips, 150 ms median.
Open: Safari/phone check.

- **P2.1 — Frame clock, pure** (`lib/frameClock.ts` + tests): `resolve(frames,
  t, maxAge)` (T1), the lead layer = finest cadence among enabled frame layers
  and its step targets (T4), and gap intervals for the coverage lanes (T2).
- **P2.2 — Playhead store**, one per window: instant `t` (parked = window
  end / live), `playing`, speed. Registry frame layers gain `cadenceMs` and
  `maxAgeMs` (frontend constants until P3's `/api/weather/layers` serves them).
- **P2.3 — Keyed raster deck** (L4): `map.ts`'s radar singleton state (frame
  list, shown/target, warm, swap timer, per-frame drain counters) moves into
  a deck per layer id; `RADAR_FRAME_RE` generalises to any weather layer.
  Mechanical — the swap/warm/lookahead behavior and its traps move intact,
  re-verified with the HaLow loop recipe (strict order, zero skips).
- **P2.4 — Frame driver** in the layer sync: per enabled frame layer, fetch
  the window's frame index, keep the sliding neighborhood around the
  playhead loaded, show `resolve(t)`; the clock advances only when every
  enabled deck has landed (L3). Needs the frames route to take an explicit
  `start`/`end` beside today's trailing `window` hours — pulled forward
  from P3.
- **P2.5 — Per-view windows** (T8): the TimeDock takes its Selection store as
  a prop; Weather holds its own instance (trailing 6 h, live); Map and Trends
  keep sharing the global one.
- **P2.6 — Playhead in the TimeDock** (T6): a playhead marker on the strip,
  play / step / speed controls, per-layer coverage lanes with the now seam
  (T4), and the three distinct states — loading, no data captured, failed —
  with the on-map gap note (T2).
- **P2.7 — Weather becomes the preset** (L2): `Weather.svelte` loses its
  scrubber, window chips and view-local clock and becomes dock + preset
  layer set; radar is offered on Map.
- **P2.8 — Resident decks**: a hidden view's decks stay loaded (cooled), so
  the Weather round-trip is instant; teardown only on toggle-off.
- **P2.9 — Tests, docs, build**, plus the on-device playback check.
- **Moved out of P2:** T9's forecast reach → P4 (nothing reads a window
  ending after now until a forecast layer exists). T7 (clock-aware warnings)
  sits in P3; until then warnings stay keep-latest and are drawn only while
  the playhead is live.

## P4 breakdown (drafted 2026-12-23 — P4.1–P4.4 built under the defaults below; **calls open for review**)

**P4.1–P4.4 as built (2026-12-23):** `ArcGisLatest` + `ArcGisLatestDriver`,
`rain_1h` / `rain_24h` / `rain_72h` / `snow` in the registry (draw order =
registry order), `keep_empty` frames, export blocks split on both axes; on
the frontend the `rain` row with its period picker, the `snow` row, slot
anchors for z-order and served legend ramps. Live captures: 2.6 / 6.0 / 7.1 MB
per rain frame, 1.7 MB snow — a month is ~11 GB of rain and ~50 MB of snow
beside radar's ~35 GB. Checked in headless Chromium against a seeded local
archive: stack order snow < rain < radar < warnings, the picker swaps
archives, legends follow the period. Not checked: an hour roll-over on the
Pi (the "replaced during capture" refusal is unit-tested only), anything on
a phone. Seen once: a 502 on a 72 h export — the frame is simply retried on
the next tick. Deployed: the Pi's first tick captured all three rain periods.

**P4.5 as built (2026-12-23):** `GribIndexed` + `GribIndexedDriver` (frames =
the hours inside retention, listed offline; one ranged read per frame through
the `.idx`), the `temp` layer (z2–z6 over the whole RTMA grid, hourly, 48
frames per run — raised from 6 on 2026-12-23: the first cap was gentler
than the Pi needs), and the capture loop's second gate: a source that lists
offline is skipped only when nothing inside retention is missing, which is
what refills an off-grid hole. `/api/weather/<layer>/value` +
`valuetiles.value_at` answer tap-for-value from the archived frame; the
frontend has the `temp` row (slot between rain and radar), a gradient legend
from the served `scale`, and the tap popup. Live on the laptop: 4 frames in
9 s, 1.8 MB each (a month ≈ 1.3 GB); point reads agree with `grib_validate`.
Once pushed, the Pi backfills the month at 6 frames per 5-minute tick —
about 10 hours, ~4.4 GB of download. Not measured: the Pi's seconds per frame.
The newest cycle is tried from 45 min past the hour and logs `FAILED: cycle
not published` on ticks where it is late — expected noise, one line a tick.


Sources re-checked live 2026-12-23:

- **Rain totals** — the QPE ImageServer's catalog holds **one row per
  subset, the latest hour only** (no history upstream, so no backfill: an
  off-grid hour is a permanent gap). Frame key = `idp_validendtime` (the hour
  the accumulation ends; `idp_filedate` is just when the file landed).
  Hourly, published 7–27 min after the hour (longer periods later). Export =
  `exportImage` with a `mosaicRule` `where` on `idp_subset` plus the matching
  `renderingRule` (`rft_1hr` … `rft_72hr`): discrete class colors, a
  24-class legend in inches from `/legend`.
- **Snow depth** — the NOHRSC MapServer has one footprint row (layer 2):
  frame key = its `idp_validtime` (daily 12Z, file lands ~18Z). Export =
  `export` with `layers=show:3`, `imageSR=3857`; **4096 px cap on both
  axes**, so a z7 CONUS master needs splitting horizontally as well. Native
  ~1 km ≈ z7. 12-class legend (inches).
- Both are "latest-only catalog + timeless export": **one driver**
  (`ArcGisLatest`) covers the plan's ImageServer-catalog *and*
  MapServer-export variants.

Items:

- **P4.1 — `ArcGisLatest` source + driver.** Catalog row → the one frame's
  instant; export has no time, so the catalog is re-read after the export and
  the frame discarded if upstream rolled in between. Export blocks split on
  both axes. A captured-but-empty frame (no rain anywhere, no snow in July)
  is **kept as an empty frame** so it is neither re-polled every tick nor
  shown as "not captured".
- **P4.2 — Rain totals**: `rain_1h` / `rain_24h` / `rain_72h` archives (T5's
  three periods), hourly, 30 d, legends captured from the service.
- **P4.3 — Snow depth**: `snow`, daily, max age 48 h, z2–z7, 30 d (L13 over
  L6's "long retention").
- **P4.4 — Frontend**: `rain` (with the period picker — one row, three
  archives) and `snow` rows; **deck z-order** = registry order through fixed
  slots (snow < rain < temperature < radar, warnings above all); **legend
  chips** for frame layers from the served `legend` / `scale`.
- **P4.5 — RTMA temperature**: GRIB fetch driver (`.idx` byte range,
  enumerable hourly keys, backfill inside retention — needs the due-gate to
  admit "has holes"), `frames_per_run` cap, the `temp` layer on
  `TEMPERATURE_SCALE`, tap-for-value.
- **P4.6 — Forecast temperature**: NDFD whole-file fetch gated on
  `Last-Modified`, latest-issuance retention, frames keyed by valid time, the
  one-layer-both-sides merge (T3) and the forecast reach (T9). Needs its own
  walk before building.
- **P4.7 — Tests, docs, build, deploy** per layer.

**P4.6 as built (2026-12-23, deployed):** `GribIssuance` + `IssuanceSource` +
`fetch_weather.fetch_issuance` (HEAD every 3 h; download only on a changed
`Last-Modified`; every frame rewritten by valid time; stale future frames
dropped; frames kept 6 h past valid; a failed attempt still counts as a
check); the `temp_fcst` archive. Frontend: `forecast: 'temp_fcst'` on the
`temp` row — frames merged observed-then-forecast, two decks in one slot —
plus T9: the axis window reaches past now by the row's Off / 24 h / 3 d
choice (default 24 h), the parked playhead stays at now, stepping and
playback carry through layers with no frames ahead (`stepTarget`). Live on
the laptop: 48 frames (71 h) fetched + decoded + tiled in 39 s, ~1 MB each.
Checked in headless Chromium against a seeded archive: live shows the newest
observed frame; steps cross into forecast and back; a tap reads the forecast
archive; the reach chips resize the window. Departures / limits: with reach
Off the newest forecast frames up to now still continue the observed ones
(the 1–2 h the analysis lags); a seam crossing that was not primed can blank
for a moment; radar and the other non-forecast layers read "no forecast"
past now.

**P4.6 calls (user, 2026-12-23):** poll for a new issuance **every 3 hours**
(one issuance is a 49 MB file — ~390 MB/day); ship the **3-day** file first,
days 4–7 later; **keep T3** — one Temperature row, observed left of now and
forecast right, merged in the frame driver; build T9's forecast reach.

Defaults taken (say so to change any): three rain periods captured rather
than one; rain/snow at 30 d; z-order as above; the radar legend stays empty
(its service exposes no class legend) while rain and snow get theirs.

## P3 breakdown (approved 2026-12-23; built 2026-12-23)

Built as listed, with these departures: **alerts start when *sent*, not at
`onset`** (T7 says onset) — an issued alert is on the public map at once and
the live snapshot already drew it that way; **the history route returns
polygon alerts only**, slim, while the store keeps every alert verbatim
(~4.4 MB per ~1 000 alerts — a month could reach a few hundred MB); **an
early-removed alert ends at the last fetch that carried it**, so an off-grid
gap understates one that outlived the gap; live warnings still read the
latest snapshot, so the panel count differs between live ("N active",
zone-only included) and scrubbed ("N of M in window", polygons); a failed
catalog query or export no longer aborts the whole run (it used to raise
past the loop); and P3.4's due-gate does not yet know about backfill (P4).

Seams found reading the code: `fetch_layer` owns the whole capture loop and
builds an `ImageServerClient` itself; `mosaic`/`archive` read bbox + zooms off
`RasterLayer`, so those fields are the common core; `archive._encode_png`
quantizes every tile (wrong for value-index tiles, where the palette is the
data); the timer polls every layer every 5 min (fine for radar, wasteful for
an hourly or daily product); `probes.weather_radar` is pinned to `RADAR`.

- **P3.1 — Package wiring.** `weather` into hatch `packages`, ruff
  `known-first-party`, mypy `files` (the flagged omission). Dry-run with it
  added: mypy clean, no import reorders. It is the only root package missing.
- **P3.2 — Split the layer spec: common core + a source spec per kind.**
  `RasterLayer` keeps id / label / bounds / zooms / retention / attribution
  and gains cadence, max age, legend and tile encoding; radar's
  `service_url` / `subset` / `export_max_h` move to an `ImageServerTime`
  source spec. One driver protocol (`reachable`, `list_frames`,
  `render(frame) → tiles`); `fetch_layer` keeps prune → diff → capture → pack
  and dispatches the rest. Radar moves onto it with identical output.
  **The P3 / P4 line (locked):** each remaining driver
  (ImageServer-catalog, MapServer-export, GRIB fetch) lands with its layer in
  P4 — a driver with no registry entry cannot be checked against its source.
  WMS drops out of the variant list (eliminated in P0 b).
- **P3.3 — Retention as a duration** (`timedelta`) per layer, replacing
  `retention_days`. Forecast's "latest issuance only" is a second policy:
  named in the spec now, built with the forecast layer.
- **P3.4 — Due-gating + a per-run budget in the one timer.** The 5-min tick
  stays; a layer is not polled before its newest frame + cadence, and a
  per-layer frames-per-run cap spreads a backfill (a month of RTMA ≈ 30 min
  of Pi CPU) across ticks, newest first.
- **P3.5 — GRIB library, pure + tested** (the P0 spikes rewritten):
  section walk + Lambert grid definition, template 5.0 unpack, template 5.3
  unpack (boustrophedon rows, primary missing values); the Lambert →
  Mercator mesh warp onto the tile-snapped master; value-index tiles (value →
  index, ramp palette, pyramid warped from a box-reduced *source grid* per
  zoom, palette PNG written without quantizing). `pack_frame` takes the
  encoding from the layer. **Fixtures (locked):** a real message is 1–6 MB,
  so pytest uses small synthetic messages built by a test-side encoder, and
  an online `tools/grib_validate.py` re-runs the P0 known-point checks
  against a live message.
- **P3.6 — `/api/weather/layers`.** Per layer: kind, label, attribution,
  cadence, max age, zoom range, bounds, retention, encoding + legend (color
  stops; offset / unit for value tiles), archive count / newest / oldest. The
  frontend registry's `clock` reads it — **server-only** (locked): the
  TypeScript constants go, no fallback copy.
- **P3.7 — Per-layer `/data` chunks** generated from the registry
  (`weather_<id>`, so `weather_radar` keeps its id) over one generic probe.
- **P3.8 — Rolling alert store (T7).** Upsert by alert id on every tick; an
  alert that leaves the active feed before its `expires` gets a `removed_at`,
  so its drawn interval is `onset … min(ends/expires, removed_at)`. A span
  route returns the alerts overlapping a window; the keep-latest route stays
  for live. **Locked:** a sidecar SQLite in the archive dir, off the main DB
  and the backup path (accepted cost: alert history is *not* rebuildable past
  upstream's ~7 days); 30 d retention (L13).
- **P3.9 — Clock-aware warnings on the frontend.** One fetch per window,
  filtered by the playhead client-side so playback never waits on a request;
  the "shown while live" limitation goes.
- **P3.10 — Tests, docs, build, deploy check.** Module/unit docstrings that
  still say "radar", `frontend.md`, `static/dist/`.

## Flagged (added during execution, not yet discussed)

- ~~Intermittent `InvalidStateError: The source image could not be
  decoded` during radar playback~~ — diagnosed and fixed 2026-12-23: the
  browser cache replaying aborted range reads with truncated bodies
  (frontend.md *Frame layers*, short range reads).

- `pyproject.toml` omits `weather` from the hatch `packages` list, ruff's
  `known-first-party`, and mypy's `files` (it is only in the strict override).
  Imports work today through the editable install's root path. **Fixed in
  P3.1.**

- **User-Agent on the new hosts.** `weather/source.py` (and the tile
  proxy/precache tools) send a contact email in the UA — the NWS/USGS
  convention. The P4 GRIB hosts (the `noaa-rtma-pds` bucket, `tgftp`) ask for
  no contact; **approved 2026-12-23:** the repo-URL UA `common/satcat.py`
  already uses, with the email form kept only where a service asks for it.

- **Tap-for-value endpoint** (read the palette index server-side at a
  lat/lon + instant) is implied by the P0 tile encoding but sits in no phase;
  **approved 2026-12-23:** with the temperature layer in P4.
