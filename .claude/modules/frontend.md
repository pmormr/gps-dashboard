# Frontend

**Van OS** — a client-side SPA (Svelte 5 + Vite + TypeScript) in `web/`, built to
`static/dist/` (committed) and served by Flask. A persistent nav shell with eleven
top-level destinations (**Home · Map · Drive · Places · Systems · Diagnostics · Trends ·
Docs · Sky · Radio · Cameras** — Cameras is still plan-tracked, `plans/cameras-plan.md`);
the map is one tab among several, not the privileged single view it once was.
Mobile-first *and* desktop-first (the primary client is a phone over the van's WiFi, but a
parked laptop now gets real multi-column content — see **Desktop layout** below): a bottom
tab bar on phones, a left sidebar on desktop. (Tab-bar trap: flex items default to
`min-width:auto`, so a wide label would push the last tab off-screen — `.nav li` sets
`min-width:0` + label ellipsis. Eleven tabs overflow the phone bar, so only
`PHONE_PRIMARY_TABS` (Home/Map/Drive/Places/Radio) stay on it; the rest fold into a
**"More" sheet** (CSS-only reveal) — the desktop sidebar still shows all eleven. And
headless Chrome on macOS floors the window at **500 px wide**, cropping `--screenshot`
below that — measure via CDP, don't trust narrow screenshots.)

## Build & serve

- **Source:** `web/` (`web/src`, `web/vite.config.ts`, `web/package.json`).
  `node_modules` gitignored; **build output `static/dist/` is committed**.
- **Dev:** `cd web && npm run dev` (Vite + HMR) with `/api`+`/tiles` proxied to a local
  Flask (`uv run python -m api.app`, which binds `127.0.0.1:8000` by default — override
  the proxy target with `VITE_API_TARGET`). `npm run check` runs svelte-check + tsc.
- **Prod:** `npm run build` → `static/dist/` → Flask `send_file`s `dist/index.html` for
  `/` and every non-`api`/`tiles`/`static` path (`api/app.py` catch-all), so client-side
  deep links resolve. **New discipline: rebuild + commit `static/dist/` before `git push
  all`** — the Pi never builds (offline constraint is runtime-only; see
  [[offline-constraint-interpretation]] in memory).
- **Vendoring → npm.** MapLibre, three, pmtiles are npm deps Vite bundles, as are the
  chart deps (LayerCake + d3-scale/d3-shape; the committed bundle is still fully offline).
  Heavy deps are **dynamic-imported** so each heavy view is its own lazy chunk and the
  main bundle stays small: `map` (MapLibre), a shared `three` chunk (`globe` +
  `overlay3d`), and the LayerCake Trends chart. The basemap **data** assets
  (`static/vendor/basemap/` style/glyphs/sprite) stay served as static files.

## Shell, routing, state

- **Shell** (`web/src/lib/Shell.svelte`) — persistent nav chrome + active-tab highlight.
  A `RouteDef.tab` maps a sub-route (`/ntp`, `/gpsd`, `/globe`, …) to its parent tab.
  The desktop sidebar **collapses** to a 60 px icon-only rail (« / » in the brand row;
  localStorage `nav-collapsed`; manual only — no auto-collapse on Drive, by decision):
  `.nav-collapsed` on `<html>` overrides `--sidebar-w` (`app.css`), which every
  full-bleed view (map host + region, globe, places) insets by, so they all widen with
  it (MapLibre tracks the container resize itself). Nested sub-destinations hide while
  collapsed and SectionNav's pill strip returns on desktop to cover them.
- **Map chrome** (`routes.ts` `MAP_CHROME` + `views/MapChrome.svelte`, rendered by `App`
  beside the routed view) — the rule: **engine-wide state gets shell-owned chrome;
  view-local state stays in the view.** The engine and the `layers`/`selection` stores
  are singletons, so the right icon rail over them (🗂 Data layers · 🎨 Map style · 📊
  Inspect) and the Map's TimeDock overlay are *declared per map route* rather than
  re-rendered by each view — Map: all three + the full dock; Weather: 🗂 + 🎨 + the
  clock-only dock (`timeDock: 'gps' | 'clock'`); Drive: 🧭 Drive HUD + 🎨 (kept short —
  a column would cover the town-compass marks along the top-right edge). Keyed by path, so panels default closed on every route change. The
  label hook (`hookLabels`) and the **layer sync drivers** (see **Data layers** below)
  install here, so a fresh load landing on any map view applies label settings and
  paints that view's layers. Views keep their own chrome: Map's annotations / ⊕ /
  legends, Drive's HUD + compass; Weather has only its ⌖ van-center button — it is a
  *preset* (weather layers on, its own window, its own camera), not a subsystem.
- **Cross-tab faults** (`web/src/lib/faults.ts`) — `activeFaults(status)` is the one place
  that decides what counts as a fault and how it reads; Home's panels and the Shell's
  fault strip both call it. Shell runs its own 30 s `/api/status` poll so a fault shows on
  every tab (a strip above the phone tab row, a block under the sidebar brand). The phone
  strip's height is reserved through `--fault-h` → `--nav-h` (`app.css`), so everything
  anchored above the bar lifts with it — **offset from `--nav-h`, never `--tabs-h`**.
  First source: `gnss_link` (`api/routes/status.py::_gnss_link` — receiver talking but no
  fix reads healthy to every service check).
- **Section pattern** (`routes.ts` `SECTIONS`, `SectionNav.svelte`, `SectionHub.svelte`) —
  the one shared treatment for "a tab with sub-destinations", replacing the old ad-hoc
  Systems button list + Sky `.views` strip. `SECTIONS` maps a tab's `to` → its sibling
  links; **Shell renders `<SectionNav>` for whichever section owns the current route**
  (keyed by `router.current.tab`), so a sub-view needs zero per-view wiring and Sky gets
  it by registering itself. `SectionHub` is the tile-grid launcher a section's landing
  renders (the **Systems** and **Diagnostics** overviews, each pairing it with a live
  glance/health board above the tiles), each tile a destination with a live one-line status
  (`HubTile`). A cross-listed link (Trends is a Systems pill **and** its own top-level tab)
  just navigates out of the section — the hub/nav are launchers, not containers.
- **Router** (`web/src/lib/router.svelte.ts`, `routes.ts`) — a tiny History-API router
  (no dep); pushState + popstate, so canvas/WebGL state survives tab switches.
- **Home** (`web/src/views/Home.svelte`) — the status glance, from `GET /api/status` (one
  aggregate read: latest fix + mode, Victron SOC/solar/load, OBD if engine recently on,
  cabin IAQ/temp, GNSS sat count/fix health, systemd service states); 5 s poll, per-domain
  staleness.
- **Stores** (`web/src/lib/stores/`) — `selection.svelte.ts` is the **global time axis**:
  the window (`mode: last|range`, anchor/from/to, live + a 30 s live tick) **is the only
  time object** (the old sub-window brush and `around` mode are gone — time-dock rework,
  2026-07). It also owns the **zoom history** (`zoomTo` pushes / `back` pops / `resetZoom`;
  backing out of a zoom taken from Live *resumes* Live), nav helpers (`shift(±1)`,
  `widen()` — 2× around center, capped `MAX_WINDOW_MS` = 1 y), and `goLive()` (reset to
  Live · Last 24h, history cleared). `track.svelte.ts` is the **shared window fetch**
  (`/api/points` → points/truncated/status + `hoverMs` + viewport `bbox`), dedup'd by
  window — driven by the mounted TimeDock, consumed by the map trail and the density lane.
  `annotations.svelte.ts` is **axis-level** (named windows: list + jump reachable from Map
  and Trends; only the pin/polyline rendering + `pendingPan` stay map-side).
  `layers.svelte.ts` is the **map-engine state** (base / theme / terrain / labels + the
  data-layer toggles — an **enabled set per view**, `isOn(view, id)` / `setOn`, plus one
  status line per layer); its style slice **persists** (`lib/mapPrefs.ts`, versioned
  `map-style.v1` — the engine seeds from the same call, so a saved light theme boots
  light with no dark flash; the data-layer toggles are session-scoped by decision) and
  it publishes the basemap **ground** as `data-map-ground` on `<html>` for overlay CSS
  (`mapGround`: dark/black vector themes = dark, everything else + USGS = light).
  `live.svelte.ts` is the **live
  position feed** (Drive view, below): a refcounted 1 Hz `/api/gpsd/live` poll with rAF
  interpolation between fixes and speed-gated heading (pure math in `lib/live.ts`,
  Vitest-covered).
- **Snippet scope trap** — content passed to a component as a `children`/snippet is styled
  and type-narrowed by the view that *defines* it, not the component that renders it. So a
  component sharing CSS with snippet content scopes it via `:global(.wrapper …)` (see
  `StatusCheckPage`), and snippet bodies must re-assert nullability (`row!` / an inner
  `{#if}`). Shared shells built this way: `StatusCheckPage` (gpsd/NTP), `DataAgeBanner`
  (place/event), `Toast` (Fridge/Radio).

## Desktop layout

The shell went sidebar-on-desktop early; the **content** got its desktop story in the
2026-07 desktop-first pass. Every view *adds* a desktop layout without replacing the phone
one. Primitives (in `app.css`):

- **`.app-page`** — caps content at `--content-max` (1140px), centers it, and is a
  **container-query root**. `.app-page--wide` opts out of the cap to fill. **Fill-vs-cap
  rule:** control/prose panels cap; dense tables fill the wider width. (At ~1440px the cap
  barely bites — the real density win is *columns*, not the cap; the cap is for wide
  monitors.)
- **`.dash-grid`** — auto-fit multi-column grid that collapses to one column; `--dash-min`
  tunes the column count. Backs the Home/Systems dashboards and the Sensors/Fridge/status
  masonries.
- **Breakpoints are pure CSS** — media queries for the shell (768px) + **container
  queries** for per-view columns (keyed off the page's own width, so they're immune to the
  sidebar). No JS viewport store; a one-pane-vs-two view uses CSS + a `detailOpen` flag
  (Places, Radio).
- **`StatPanel.svelte`** — the one glance-panel recipe (uppercase name + big headline
  metric over a stat-cell grid) shared by Home's status board and Systems' live glance. A
  headline carries a tight `unit` suffix and/or a spaced `alt`; `dim`/`note`/`warn` cover
  staleness/fault; `statMin` tunes stat-cell density.
- **Master-detail is inline-per-view, not yet a shared shell.** Radio (log list | player
  detail, CSS-grid + container query) and Places (list | detail) each roll their own;
  Sky/Passes chose a **dense sortable table** over master-detail. Extract a shared shell
  only when a third caller needs it.

## Map view (`/map`)

A **hybrid Svelte-native** view: the real renderers stay imperative as thin TS modules;
all chrome is idiomatic Svelte, with stores as the seam (UI intent → engine façade).

- **Engine** — `map.ts` is the single `MapView` MapLibre façade (the only module that
  touches MapLibre). `mapHost.ts` keeps the `#map` element **alive across routes** as a
  body-level singleton translated off-screen off-route (never `display:none`, which blanks
  the WebGL buffer). One engine is one camera, so the host also keeps a **camera per
  view** (`cameraMemory.ts`: saved on `hideMap(view)`, restored by `showMap(view)` as a
  jump; Weather's first visit fits the lower 48; Drive is exempt — its follow loop owns
  the pose). Basemaps + terrain DEM draping live in **`.claude/modules/basemaps.md`**.
- **TimeDock** (`TimeDock.svelte` + `TimePicker.svelte`) — the **shared** Selection-axis
  chrome (rendered by Map as the bottom overlay and by Trends above its chart — one
  interaction grammar on one axis; it takes its axis as a prop, and Weather mounts it
  with `gps={false}` — picker, nav and the playhead bar, without the density strip,
  the shared track fetch, or bookmark/save): picker trigger, nav cluster (`◀ ⊖ ▶`, `↩` when
  history is non-empty, LIVE pill / Go-Live button), the strip, status, and the action
  row (**💾 Save window** = name the current window → a range annotation, works with zero
  points; **📍 Bookmark Here**, Live only). The picker popover is compact: preset chips +
  Live toggle commit immediately, From→To is the one staged edit, and a **Saved windows**
  section lists annotations with jump-on-click. The nav cluster is right-anchored with
  width-reserved slots (status is the flex spacer) so repeated ◀/↩ taps never chase a
  moving button. The dock drives `track.ensure(range)` — one fetch per window change.
- **TimeStrip** (`timestrip.ts`) — the kept-imperative canvas island, now **drag-to-zoom**
  (Trends semantics everywhere; no brush): drag = rubber-band → `zoomTo`; wheel = zoom
  around cursor (preview redraws per step, store commit — and the refetch — debounced
  ~200 ms); double-click/Backspace = `back()`; ←/→ shift; +/− zoom; annotation bands/
  ticks are **click-to-jump** (a 250 ms delayed-click guard lets double-click stay
  "back"). One draw pass: density-coverage fill + red stop-dwell blocks + annotation
  bands/ticks + the rubber-band. Its axis is the **requested window**, not the data
  extent, and it always renders — an empty window stays navigable. Hover emits
  `track.hoverMs` (the map's ghost dot) + tooltips.
- **Data layers** — one registry (`lib/layerRegistry.ts`, pure): every overlay is a
  `LayerDef` (group, time model, the views that offer it, per-view default). *Which
  layers are on is per view*: Map and Weather each own an enabled set, so a trip to
  Weather leaves Map as it was. `lib/layerSync.svelte.ts` holds one driver per layer —
  sync while on for the routed view, clear while off — mounted by `MapChrome`, so
  entering a view repaints exactly its set and nothing lingers on the keep-alive
  engine. Map adds only Map-only paint on top (annotation overlays, the search-results
  set, the hover ghost) and the queued camera requests. Traps:
  - **Drivers wait on `mapHost.whenShown(view)`.** The track driver's refit is the one
    driver action that moves the camera; run before the view's camera restore it
    would be stomped by the restore's jump.
  - **`track.refit` is consumed by the track driver** — the trail refits once per
    window fetch, not per mount (a remount refit would discard the remembered camera).
  - **Drive is passive.** It resolves to Map's set and the sync only *clears* what Map
    has off; a live places driver would refetch on every frame of the follow loop
    (each `jumpTo` fires `moveend`).
  - **Loaders carry supersede tokens** (`phone.ts`, `places.ts`, `drone.ts`,
    `weather.ts` warnings): a fetch resolving after its layer was cleared must paint
    nothing, or it resurfaces on the next view.
- **Borders** (`lib/borders.ts`, pure layer specs; the `borders` registry row, on by
  default in Weather) — country + state lines redrawn *over* the weather decks, under
  the warnings and labels. The basemap's own boundary lines are hairlines in the line
  stack below every deck, so no deck opacity surfaces them. Cased, with the core
  flipped by `mapGround` so it reads on bare ground and on any palette color. Drawn
  from the style's `protomaps` source; a raster base gets its own source on the same
  archive, capped at z7 so one line never pulls street-zoom tiles. **Counties are not
  available at weather zooms** — the archive carries them from z8 only (country z0,
  state z1), so a county row needs a separate asset.
- **Time axes + playhead** — a window is a *range*, the playhead an *instant* inside
  it. `stores/axis.svelte.ts` pairs a Selection store with a `PlayheadStore` and the
  frame lists loaded for it: `mainAxis` (Map + Trends share the global window) and
  `weatherAxis` (Weather's own trailing 6 h, live) — `axisFor(view)`. Parked, the
  playhead rides the window's end; `PlayheadBar.svelte` (in the TimeDock, only while
  the view has a frame layer on) scrubs it on a continuous track with one coverage
  lane per frame layer. The time rules are pure and table-tested in `frameClock.ts`:
  a frame resolves as the newest ≤ t within the layer's `maxAge`, *except live*,
  which shows the newest regardless with an age label;
  stepping/playing follows the finest-cadence enabled layer where it has coverage
  and carries on through the nearest frame of any layer where it has none
  (`stepTarget` — radar ends at now, a forecast does not), looping the window.
  **The window can reach past now:** while the selection is live and the view has a
  forecast-bearing layer on, `axis.window` extends right by `layers.forecastReachMs`
  (the row's Off / 24 h / 3 d / 7 d chips). The selection itself is untouched (the track,
  Trends and the density strip still end at now), the parked playhead sits at *now*,
  not at the window's end, and the live frame is the newest at or before now.
  On Map the hover ghost dot also marks a scrubbed playhead on the trail.
- **Frame layers** (radar; each raster after it is a registry entry with
  `time: 'frame'`) — a frame layer's clock (cadence + max age) is **served, not
  declared**: the backend registry owns it, `stores/layerMeta.svelte.ts` reads
  `/api/weather/layers` once, and the frontend table carries no copy. Until that
  load lands a frame layer has no clock and draws nothing (a failed load retries).
  `layerSync`'s frame driver loads the window's frame index (reaching one max-age
  past the left edge), keeps a `LOADED_FRAME_CAP` neighborhood around the playhead as
  the layer's **deck** (`map.ts`, keyed by layer id), and shows the resolved frame; a
  gap shows nothing. One clock per view advances the playhead a lead frame per dwell,
  **only while no deck has a swap pending** (`deckSwapPending()`), so speed is a
  minimum dwell however many frame layers are on. Traps:
  - **A deck is keyed by its archive, not its row.** A layer with `variants` (rain's
    accumulation period — one panel row, three backend archives) draws from
    `layers.archiveOf(id)`; the clock, the frames fetch and every `view.*Deck*` call
    take that archive, while the axis, status and opacity stay keyed by the row id.
    Picking another variant clears the sibling archives' decks and the row's frame
    list before the new one loads.
  - **A row may be two archives joined at now.** `forecast` on a registry row names
    the archive whose frames (keyed by valid time) continue the row's own:
    `mergeForecast` keeps the observed frames and appends the forecast ones after the
    newest of them, the axis remembers where the forecast starts
    (`forecastStart` / `archiveOfFrame`), and the driver loads and shows each frame
    from its owner's deck — both decks share the row's slot. The row steps by the
    two archives' combined clock (`layerClock`: finer cadence, longer max age), but
    **max age is per frame** (`mergedMaxAge`): an observed frame ages by the
    observed archive, a forecast frame by the forecast's — one row-wide span would
    have to be the forecast's long one, and a hole in what was observed would draw
    a stale frame instead of reading as a gap. Crossing
    the seam hides one deck as the other's frame is requested, so an unprimed
    crossing can blank for a moment.
  - **Draw order is by slot, not by load order.** `deckSlot(id)` (`FRAME_STACK`:
    snow < rain < temp < radar) names an invisible anchor layer (`wx-slot-N`) each deck
    inserts its frames under; warnings sit above every slot.
    `__vanos.map.getDeckLayerOrder()` lists the stack for checks.
  - **Frame-layer legends are served.** `LayerLegends` draws a chip from the raster
    entry (`layerMeta.rasterOf`): class swatches from `legend`, or — for a
    value-index layer — a gradient from `scale` (`scaleRamp`, which skips the
    encoding's clamp-end stops). Mounted on Map and Weather.
  - **Tap-for-value.** While a layer whose served entry has a `scale` is on, a click
    on *bare* map (`view.onTap` — clicks over a geojson overlay feature or a basemap
    POI are left to their own popups) reads `/api/weather/<archive>/value` for the
    frame on screen and shows it in the engine's info popup.
  - **Off in this view ≠ torn down.** A deck another view loaded is *hidden*
    (`setDeckHidden` — sources and tiles kept), so the Weather round-trip repaints
    instantly; `clearDeck` runs only when the layer is switched off where it was on.
  - **Warnings have two sources.** Live, the latest snapshot (`…/warnings/geojson`,
    re-read every 5 min; its count includes zone-only alerts that cannot draw). Off
    live, the window's alert history (`…/warnings/history`, polygons only) is fetched
    once and `alertsAt` filters it per playhead instant — no request per tick, and
    the map source is rewritten only when the active set changes (`alertSetKey`).
    Both loaders share one supersede token.
  - **Deck swap rules** (`map.ts`; each one was a shipped regression first).
    Frame selection is `raster-opacity` between a shown and a target frame: a warm
    target swaps at once, a cold one goes visible and swaps when its tiles land,
    so scrubbing into unloaded archive holds the last frame instead of blanking.
    - **Never gate on `map.isSourceLoaded()`** — it reads false indefinitely for
      these raster sources and wedges the swap. Residency is our own count of
      in-flight `pmtiles://` reads per frame; the target draining to 0 completes
      the swap, with map `idle` and a 2500 ms ceiling as backstops only.
    - **Under playback any delayed or whole-deck warm starves** — ticks land
      inside every delay window, and a 48-layer burst queues hundreds of tiles
      ahead of the frame the loop needs next on a slow link. While playing, only
      the next 4 frames are primed (`PLAYBACK_LOOKAHEAD`) and passed frames stay
      visible; the whole-deck warm runs only when paused, on `idle` with no delay.
    - **Camera moves cool the deck**: non-shown frames go `visibility:none` on
      `movestart` and re-warm on `idle`, so a pan fetches one frame's tiles, not
      the neighborhood's.
    - Neighborhood recentering is *throttled* (150 ms), not debounced — a
      debounce never fires during playback or a drag.
    - First paint of a weather view takes ~5–10 s over HaLow: page-load link
      saturation, not a deck fault.
  - **Short range reads** — the browser HTTP cache can replay a range read that was
    aborted mid-download: full `Content-Length`, truncated body (~1 read in 400
    during playback, since every swap and camera move aborts reads). It surfaced as
    `InvalidStateError: The source image could not be decoded` and a blank tile.
    `CheckedFetchSource` (`map.ts`) refetches a short body once with `cache:
    'reload'`; every pmtiles archive opens through it.
- **Layer-system + time-model decisions** — code anchors to these numbers
  (the weather tier's own L-numbers are in `weather.md`).
  - **L1** — one registry, *per-view* enabled sets and cameras.
  - **L2** — Weather is a preset tab over the same engine and panel, not a
    separate view; weather layers are offered on Map too.
  - **L3** — no cap on animated rasters: heavy selections load slowly, never
    skip (the playback clock holds on every deck).
  - **L4** — one deck per layer archive, all sharing the swap machinery.
  - **L11** — Drive is passive on Map's set: no Data layers button, no set of
    its own.
  - **T1** — every frame layer exposes sorted frame instants, a cadence and a
    `maxAge`; a frame resolves as the newest ≤ t within `maxAge`. Forecast
    frames resolve by valid time.
  - **T2** — gaps are gaps and say so: *loading*, *none captured* and *failed*
    read differently. Live is the one exception — newest frame regardless of
    age, with an age label (off-grid, stale-but-labelled beats blank).
    *Failed* means the frame-index fetch failed; a single tile that fails to
    load is not surfaced.
  - **T3** — observed + forecast are one layer where both exist, on one ramp.
  - **T4** — stepping follows the finest-cadence enabled layer; the rest follow
    by resolving.
  - **T5** — an accumulation period is a layer option, not the clock.
  - **T6** — the playhead lives in the TimeDock; Drive has none (pinned live).
  - **T7** — warnings follow the playhead through the alert history.
  - **T8** — the window is per view: Map + Trends share one, Weather has its own.
  - **T9** — a live window may end after now, by the forecast reach.
- **Right icon rail** (shell-owned — `MapChrome.svelte`, see **Map chrome** above) —
  replaces the old floating-panel stack: 🗂 **Data
  layers** (`DataLayers.svelte`, rendered from the layer registry: one row per layer
  the routed view offers, plus **everything
  POI** — the one category filter *and* the density slider: the group chips +
  `labels.ts` zoom offset govern the basemap's own `pois` marks *and* the
  places overlay together; `layers.placeGroups` is the single selection, the old
  labels `POI_GROUPS` is gone), 🎨 **Map style**
  (`MapStyle.svelte`: base map OSM-vector/USGS-raster + refresh, minor street
  names, 3D terrain + exaggeration), 📊 **Inspect**
  (`InspectPanel.svelte`:
  derived window stats from `GET /api/obd/economy` — duration/distance/speeds/fuel/MPG/
  moving/idle; fetches only while mounted = open). Exclusive-open; desktop = anchored
  card, mobile = bottom sheet; defaults closed. (Two former rail items are gone by
  choice: the Marks panel — the timestrip's drag-to-zoom + Create Range replaced live
  range construction — and the ⛶ viewport filter, a bbox mode on the shared
  `/api/points` fetch judged more confusing than useful; the API's `bbox` param
  remains.) The desktop card stops above the TimeDock (`--dock-h`, measured by
  `MapChrome`) and scrolls. Drone/phone/places **legends are on-map chips**
  (`LayerLegends.svelte`) under the top-left annotations cluster, shown only while that
  layer is on. Drone: `drone.ts` lazily imports
  `overlay3d.ts` (three.js tracks at MSL); phone: `phone.ts` color-by-mode breadcrumb +
  visit pins, following the window; places: `places.ts` pins (colored circle + the
  unified sprite icon) — **viewport-driven** (moveend refetch, parks-only below z6),
  *not* time-windowed. **One icon language** (`icons.ts`): the basemap `pois` layer,
  the overlay pins, and the HTML chips/legends/sheets (`PoiIcon.svelte`, CSS-mask
  SVGs) all render the vendored Maki/Temaki set, category-colored. **Every basemap
  mark is a tap target**: the tile feature id decodes (`icons.ts` codec,
  planetiler `type·2⁴⁴+osm_id`) → `/api/places/lookup` → the same `PlaceSheet.svelte`
  a pin opens; unresolved marks (vintage skew/excluded kind) get the sheet's minimal
  stub mode. Overlay rows suppress their basemap twins (`labels.ts` composes the
  `pois` filter: categories × zoom gate × suppressed feature ids). The
  map's places role is **waypoints only**: browsing/search lives in the
  Places destination. Subsystems: **`.claude/modules/drone.md`**,
  **`.claude/modules/phone.md`**; places tier: **`.claude/modules/places.md`**.
- **Annotations** (`AnnotationsDrawer.svelte`, `AnnotationForm.svelte`, store) —
  annotations are **named windows** (pure time metadata; any tier replays against the
  bounds). Drawer (side desktop / bottom sheet mobile) is the management UI: list, ✎ edit
  / × delete, per-range fuel economy lazy-filled from `/api/obd/economy`. Jumps restore
  the window (range → exact; point → current width centred on it) and pan to the nearest
  fix. Map overlays: cyan range polylines, amber point pins; matching strip bands/ticks
  (both click-to-jump). Annotations button + **⊕ FAB** (recenter on latest raw fix) stay
  top-left. **Hover-scrub:** hovering the strip shows a ghost dot at that moment's
  position (`track.hoverMs` → binary-search nearest fix → a DOM marker).

**View behavior.** Default Live, last 24h. The map re-centers only on a fresh (non-live-
tick) window load or an annotation/⊕ click — otherwise free pan/zoom (browsing
≠ navigation). Returning to the Map tab does not refetch or refit (the store dedups; the
camera keeps your place). Decimation is server-side + size-aware: the client always
asks `limit=20000`.

## Drive view (`/drive`)

The "currently driving" view — the shared map engine under driving chrome, plus
the seed of navigation: a destination store + straight-line chevron (no router —
`plans/navigation-plan.md` builds the routed tier on top). Every camera/readability
knob is a named constant in `lib/follow.ts`, tuned from road feedback (zoom 17
crawl / 13 highway, ×1.4 labels as of the 2026-07-09 retune).

- **Live chain** — `/api/gpsd/live` (TPV-only gpsd snapshot; reads gpsd, not the DB) →
  `stores/live.svelte.ts` (1 Hz poll, rAF interpolation one poll-interval behind real
  time, heading speed-gated at ingest so the camera holds bearing at stoplights) →
  Drive's follow `$effect`.
- **Follow camera** — course-up, `FOLLOW_PITCH_DEG`, speed-scaled zoom with slew
  rate-limiting; the knobs are named constants in `lib/follow.ts` (pure, Vitest), tuned
  on the road — and three are **user settings** layered over those defaults in the
  Drive HUD panel (`drive` store): the zoom at full speed, the speed at which it is
  reached, and the slew cap (the "ramp"). The loop `jumpTo`s per frame (the store's interpolation *is* the easing);
  the one `easeTo` is the enter transition, and per-frame sets hold off until it ends
  (a jumpTo would cancel it).
- **Gesture suspend** — user input carries `originalEvent` on `movestart`, per-frame
  jumpTo doesn't; that's how `MapView.onUserMove` tells a pan from the follow loop.
  Suspend shows a ⌖ Recenter pill; recenter re-eases in.
- **Puck** — `MapView.setPuck`: a map-rotation-aligned DOM marker (chevron), so it
  survives style swaps like the ghost dot. The Map view has no live dot to conflict
  with (its ⊕ FAB is a one-shot read).
- **Handoff contract** — the engine is a keep-alive singleton: Drive on leave clears
  the puck/breadcrumb/destination pin, unsubscribes gestures, resets label scale, and
  restores a flat/north-up camera (60° if the 3D toggle is on). The restore must be an
  **instant jump, never an ease**: Map mounts right after and its first camera command
  `stop()`s any in-flight animation, freezing the pitch mid-restore (the once-shipped
  stuck-tilted bug). The handback covers a next view with no remembered camera;
  `mapHost` restores one that has. Data layers are Map's set as Map painted it — Drive
  is the same map with a different camera (see **Data layers**: Drive is passive).
- **HUD** — a bottom bar (big mph, 16-wind heading + degrees, altitude ft), read from
  the **raw** fix, not the interpolated pose (interpolation would only add display
  lag to numbers).
- **Records + elevation sparkline** — one compact HUD row: speed with the heading
  and wake readout under it, ALT with a 2 h sparkline, and a `TODAY hh:mm` cell
  (▲ high / ▼ low, the day's start in the key), off a 30 s
  `/api/points/elevation` poll (60 s mean buckets, 3D fixes only — raw altitude
  jitters ±10 m) folded with the live fix each tick (`lib/records.ts`, pure) so a
  new high registers the second it happens. "Today" runs from the end of the last
  stop ≥ 4 h (processor dwell rows, open dwell included), capped 24 h back — not
  local midnight (the Pi's zone doesn't follow the van).
- **Town compass** (`views/DriveCompass.svelte` + `lib/compass.ts`, pure) — a
  **ring** of marks around the map's edge (the area above the measured HUD): each
  mark sits where the ray from the van (map centre) at its relative bearing meets
  the edge, so ahead is the top, behind the HUD's top edge, and a town being
  passed slides down the side — no strips, no fold, no snap. Marks are GeoNames
  settlements from `/api/places/nearby` (name · compact population (`4.2k`, `715k`, tier-coloured) · miles; the ring dot's diameter is tier-sized too — `tickPx` — the at-a-glance cue;
  colour/weight by population tier; **size + opacity by proximity**, normalised
  per tier — `proximityScale`, how deep inside its *own* radius — so a near
  village grows while a metro keeps a mid size from afar). Membership is four
  mechanisms, not one score: per-tier visibility radius (client-owned
  `TIER_RADII_KM`, passed to the server widened by the leave band), **metro
  shadowing** (a smaller place within ~10° and the same distance band of a bigger
  one is hidden — Denver's suburb ring otherwise fills every slot before Denver),
  slot quotas by tier, and hysteresis (leave band + a sticky seat at the slot
  cutoff). Candidates refetch after 2 km / 60 s; distance + bearing are recomputed
  from the raw fix each selection (server values age with every metre); selection
  runs per fix, placement per frame off the smooth heading. Labels place greedily
  in 2-D (priority: tier, then distance; edge spot, else one row inward, else
  dropped) with an estimated size — no DOM measurement per frame (`labelSize`: the
  font sizes are constants in `compass.ts` — 16 px names, 18 px cities, 12 px meta —
  handed to `drive.css` as custom properties on the ring root, so the estimate and the
  paint can't drift). Two knobs are **user settings**, not constants: the ring cap
  (total marks; the metro/town quotas are reserved seats trimmed to the cap, villages
  take the remaining room, and leftover room fills nearest-first across tiers — a
  town-dense area otherwise leaves the cap inert) and
  the label edge inset (along the edge *and* at the corner clamp) — the **Drive
  HUD** rail panel (`views/DriveHud.svelte`) over the `drive` store, persisted by
  `lib/drivePrefs.ts` (the `mapPrefs.ts` shape: versioned key, field-wise
  validation). The halo follows the basemap **ground** (`:root[data-map-ground]`,
  set by the layers store): white-in-black over dark themes, dark text in a white halo
  with darkened tier accents over light themes / USGS. The one
  **overlap-free guarantee is only against other marks**: the status pill (bad fix
  only) may sit on a dead-ahead label; the wake readout therefore lives inline in
  the HUD, not floating. The HUD's **centre readout** is the current town
  (`currentTown`, bound out of the compass): the candidate the van is *deepest
  inside* by its tier's in-town radius (`TOWN_RADII_KM`; distance ÷ radius, so a
  city centre 5 km off beats a village 1.4 km off; the incumbent holds to
  `LEAVE_FACTOR`), labelled IN, else the nearest candidate labelled NEAR · distance;
  **GNIS hamlets** (`hamlets_km` on the nearby read → tier 0, no population — the towns
  under GeoNames' 500-resident floor) are the fallback when no populated town contains
  the van, and earn ring marks within `HAMLET_RING_KM` (4 km) at village priority,
  grey and population-less — "Name, ST"
  (`placeLabel`: the importer's admin1 *name* → postal code via a static US/CA map in
  `compass.ts`; `/api/places/nearby` surfaces `region`/`country` from the row's details) +
  tier-coloured population, then the town's **area stats** (`lib/townStats.ts`, one
  `/api/places/<id>/stats` read per town change): `INC $87k · HOME $942k`, then a
  second, wrapping line `VIOL 0.9× · PROP 1.8× · STAY $125` — crime as a multiple of
  the national rate, lodging as this month's federal per diem — and a cap beside the
  name of a college town. A wider region's figure is dim with a `~`; a crime cell that
  could only show the national figure is left out. `townStats` pref in the Drive HUD
  panel; places.md "Area statistics". The readout renders twice and a container query on
  `.drive-hud` picks one: under 520 px (a phone, where speed + ALT + TODAY leave the
  row no room) it is its own line above the row, otherwise the centre cell.
  The readout is a button: a tap opens the **layer card** (`views/DriveLayerCard.svelte`)
  above the HUD — one row per region of the town's chain (town / county / metro / state
  / US) with the figures set *at that layer* (a blank cell shows which layer a readout
  figure came from; the US row carries the national crime rate itself), and each crime
  figure's trail since 2000 as a multiple of the national rate, drawn as a trailing
  3-year average on a scale that always holds 1× (`layerRows` / `crimeTrends` /
  `trendGeometry`). The whole card is one close button; it also closes on a second
  readout tap or after 20 s.
  Tap-to-navigate is deferred to the navigation plan. Road
  tuning is open: `plans/drive-hud-plan.md`.
- **Compass mini-map** (`views/DriveMiniMap.svelte`, top-left) — a north-up rose
  with the heading chevron at its centre (the direction read the course-up main map
  loses); with the Drive HUD pref on, a **second MapLibre instance**
  (`createMiniMap` in `map.ts`: non-interactive, fixed user-set **regional** zoom, default z6 — state-level context, not street detail,
  the engine's cached styles, follows the `layers` base + theme) renders under it,
  centred on the interpolated position each frame. Created/destroyed with the view,
  unlike the keep-alive engine. Off = the rose alone, the fallback if a second WebGL
  context taxes the phone. Its box is an **obstacle** for the town ring
  (`placeMarks` `obstacles`), so labels under it move inward or drop.
- **OBD strip** — a second HUD row (RPM, coolant °F, fuel %, GPH, KW) off a 5 s
  `/api/status` poll; `fuel_rate_lph` is derived server-side into the `van` block
  (`common/obd.py` speed density) and `power_kw` on top of it at a constant BSFC —
  fuel-equivalent brake power, so a warm idle reads a few kW, not zero. Engine-gated: `obd_link === 'online'` + rpm > 0 +
  a 30 s freshness check against the payload's own `now` (server clock, immune to
  client skew); sustained poll failure drops the snapshot client-side, since a
  frozen payload freezes its `now` too.
- **Destination chevron** — `stores/destination.svelte.ts`: a localStorage-persisted
  **value snapshot** `{name, lat, lon}` + provenance-only `source`/`sourceId`
  (place ids churn on full-replace re-imports — never dereference; the
  navigation plan attaches a route *alongside* this object, and a trip-planner
  saved place/trip stop just materializes into the same shape). Producers:
  "Navigate here" on the shared `PlaceDetail`, and a long-press/right-click
  dropped pin (`MapView.onLongPress` — hand-rolled 600 ms timer with move-slop
  cancel; pins are ephemeral, saving them belongs to the planner). HUD cell shows
  great-circle distance + a course-relative `▲` (absolute cardinal when parked —
  no course); tap clears (no confirm — recoverable). No rotation CSS transition:
  rel wraps 359→1 exactly at dead-ahead and would spin the long way.
- **Voice memo button** — a floating 🎙 on the HUD's top-right corner; the recorder is
  `stores/memo.svelte.ts` (a singleton, so an upload outlives the view), the rules are
  pure in `lib/memos.ts`. Capture needs a secure context — dimmed on the plain-http
  fallback. Still plan-tracked: `plans/voice-memos-plan.md`.
- **Label scaling** — `MapView.setLabelScale(LABEL_SCALE)` on enter, `1` on leave:
  multiplies every vector symbol layer's `text-size` by scaling expression
  *outputs* (a zoom `interpolate` can't be wrapped in `['*',…]`), restoring
  captured originals; re-applied across style reloads. Vector base only — raster
  labels are baked pixels.
- **Wake readout** — a top-right chip (`WAKE API` / `WAKE VID` / amber `WAKE ✕`)
  polling `wakeLockStatus()` at 2 s, so on-device verification of the fallback
  video is a glance.
- **Breadcrumb** — seeded from `GET /api/points/recent` (raw tier — the processed
  tier's open segment lags the processor cursor and would stop short of the van),
  then live-extended per fresh fix via `extendCrumbs` (`lib/live.ts`): a 5 m movement
  gate (a parked van must not grow a fuzzball), 30 min age trim, and an
  oldest-half decimation at the count cap. Rendered as a puck-blue engine layer
  (`MapView.setBreadcrumb`) above the red history track, below place pins.
- **Wake lock** — `lib/wakelock.ts`: the real API needs a secure context, so it engages
  at `https://van.pmormr.com` but not on the plain-IP http fallback, which uses the
  NoSleep-style invisible looping video (~1.6 kB `web/src/assets/wakelock.mp4`,
  Vite-inlined, offline-safe; seek-back instead of `loop` — some iOS versions pause
  tiny looping videos). Same split for the clipboard: `lib/broadcast.ts` `copyText`
  uses the async Clipboard API in a secure context, `execCommand` fallback otherwise.

## Other views

- **Places** (`Places.svelte`, `/places`) — the "where do we go next"
  browser over the places tier; the map keeps only waypoints. Master-detail
  (email-client) layout: a list pane (Places / Events modes, server-`q` name search
  debounced, kind chips, **Near me** ↔ **Everywhere** anchor toggle — live fix,
  distance-sorted, ~±1°) beside a detail pane rendering the shared
  `PlaceDetail.svelte` / `EventDetail.svelte` (also used by the map sheet). Desktop
  shows both panes; mobile shows one (list → detail with back). Browse state is a module
  singleton (`stores/places.svelte.ts`) so the session survives tab switches;
  "Show on map" queues `layers.pendingZoom`, enables the pins layer, and navigates —
  Map.svelte consumes the zoom once the engine is up.
- **Systems** (`Systems.svelte`) — the physical-subsystem section. Its Overview is a **live
  glance dashboard** (House power / Cabin / Fridge `StatPanel`s in a `.dash-grid`, from the
  already-polled `/api/status` + `/api/sensors` — no new fetching) *over* a `SectionHub`
  tile grid (**Sensors · Trends · Fridge**, each with a live one-line status). The old
  landing (a per-node card wall + a buried diagnostics button list) is gone — the cards
  moved to Sensors, the service/infra diagnostics split off to Diagnostics (below).
- **Diagnostics** (`Diagnostics.svelte`, 🩺) — the service/infra **health** section, split
  from Systems in the desktop pass so Systems stays "van subsystems". Overview is a health
  board of status tiles (statuses from the `/api/status` aggregate); sub-destinations:
  **Time** (`Ntp`, `/api/ntp`), **GPS** (`Gpsd`, `/api/gpsd/status`), **Logs** (syslog,
  `/api/syslog`), **Media** (mediamtx, `/api/mediamtx`), **Offline data** (`Data`,
  `/api/data/status`; its tile status is static — freshness would need a third read).
  Mechanically one `NAV` entry + a split `SECTIONS` + a `tab` retag of five routes in
  `routes.ts`. The GPS/Time/Logs/Media drill-ins share `StatusCheckPage` (checks | detail
  masonry).
- **Sensors** (`Sensors.svelte`, `/sensors` under Systems) — the per-node house/van/cabin
  telemetry (from `/api/sensors` + `METRIC_META`: grouped, unit-converted, per-section
  liveness) split out of the Systems landing. Every `chart:true` metric carries an
  **inline sparkline** and is a tap target into Trends preloaded on that channel — the
  glance↔history bridge (the harder channels only read against time). Sparklines are
  **one batched `/api/sensors/series` call** for all chartable addresses over a fixed
  recent window (12 h, ~60 buckets); the server fans out one query per sensor, so it's
  never one fetch per sparkline. The sparkline itself is a cheap inline-SVG
  `charts/Sparkline.svelte` (`sparklinePath` in `charts/util.ts`, Vitest) — **not** the
  LayerCake `Trend.svelte`, since a card holds dozens. Tap → `stores/trends.svelte.ts`
  `trendsHandoff.open([addr])` + navigate `/trends` (mirrors `layers.pendingZoom`).
- **Fridge** (`Fridge.svelte`, `/fridge` under Systems) — the CFX3 control head
  (`/api/fridge/*` — backend in `.claude/modules/sensors.md`). Status polls every
  15 s (DB-backed, cheap — the online banner wears the reading's age); writes are
  zone setpoint (stepper clamped to the fridge-reported ranges, explicit Set) and
  zone power (**inline confirm on OFF** — contents-will-warm guard; ON posts
  directly). A successful write's live read-back overlays the ≤60 s-stale
  snapshot until the reader catches up (`overrides` map, TTL'd). The DC history
  card renders the stored `fridge_history` tier per span (hour/day/week) through
  the shared `charts/Trend.svelte` — lazy-loaded like Trends so the chart stack
  stays out of the main bundle; `lib/fridge.ts` holds the pure seam
  (history→series adapter, setpoint clamp, presented-unit °C/°F formatting)
  under Vitest.
- **Trends** (`Trends.svelte`, `/trends`) — a **top-level tab** (📈) and the natural
  expand target of a Sensors sparkline: on mount it consumes a queued `trendsHandoff`
  selection in place of its Victron-battery default, over the shared Selection window.
  The configurable trend-graph
  explorer: a registry-driven metric picker over any sensor channel (grouped by domain,
  `chart:true` columns from `/api/sensors`), overlaid on one bucketed/aligned chart
  (`GET /api/sensors/series` — contract in `.claude/modules/sensors.md`), with
  moving-average smoothing (global control + per-metric defaults from `METRIC_META`,
  e.g. `fuel_level_pct`), an optional min/max envelope band, dual-axis-by-unit, and
  localStorage presets. Renders the **shared TimeDock** above the chart (same axis +
  strip as the Map — chart drag-zoom goes through `selection.zoomTo`, double-click
  `resetZoom`; the dock's density lane shows GPS activity as context). Chart components
  live in `web/src/lib/charts/` — LayerCake composed as Svelte layers (`Trend.svelte`
  container + `Line`/`Band`/axes), dynamic-imported as its own chunk; the load-bearing
  pure logic (smoothing, series alignment, `pixelToTime` drag-zoom inversion,
  `lineSegments`) is in `charts/util.ts` under Vitest. **Sparse-data invariants:** the
  server returns a *dense* bucket grid with nulls, so lines are gap-bridged —
  `lineSegments` splits a series into runs only where a gap exceeds `gapFactor`× the
  median sample spacing (cadence-agnostic, no per-channel config), singleton runs draw
  as dots so brief engine-gated bursts stay visible, and an all-null window shows a
  "No data in this range" overlay instead of a silent blank plot. Replaces the retired
  legacy `/sensors`.
- **Docs** (`Docs.svelte`) — browses **and edits** the synced `paul-network-docs` Obsidian
  vault (`GET/PUT /api/docs/file`, `GET /api/docs/tree`). Two-pane: a collapsible file
  tree (dirs toggle, default expanded; the active doc's ancestors auto-expand so deep
  links never land hidden) + the rendered markdown. `docs.ts` is the render seam — markdown-it (raw HTML disabled, so no
  sanitizer dep), **lazy** mermaid for diagrams (its own dynamic chunk, loaded only on docs
  with a `mermaid` block), and relative-`.md` link resolution → in-app `/docs/<path>`
  navigation (the route is `prefix`-matched in `router.svelte.ts` so
  `/docs/rex/devices/foo.md` deep-links). Edit mode: `docsEditor.ts` wraps CodeMirror 6
  (**lazy** — its own chunk, loaded on the Edit click), draft preview through the same
  renderer, saves via `PUT` with the GET's content-hash `ETag` as `If-Match` (409 → the
  file changed underneath; the server auto-commits — see `api/routes/docs.py`). Edit-only
  by design: file creation/rename stays a laptop/Obsidian operation. The vault is read from
  a separate bare-repo checkout on the Pi — see CLAUDE.md Deployment.
- **Sky** (`Sky.svelte`) — the passes schedule (`/api/passes`), rendered as a **dense
  sortable table** on desktop (Sat/System/When/Rise/Peak/Set/Dur/Signal, sticky header) and
  the tall cards on phone, container-query toggled; **globe**
  (`globe.ts`, lazy three.js, PC-only) and **skyplot** (`skyplot.ts`, 2D-canvas) are
  reached via the shared section-nav (Passes/Skyplot/Globe), which replaced Sky's own
  `.views` card strip. The observatory subsystem is in **`.claude/modules/observatory.md`**.
- **Radio** (`Radio.svelte`) — Icom ID-5100A control head (freq/mode/S-meter + CTCSS +
  repeater; `/api/radio/*`), with an honest offline head when rigctld is down. Desktop lays
  it out as readout / operate column / configure masonry / **master-detail** log inbox
  (scrollable list | sticky player pane, CSS-grid via container query); phone stays the
  stacked single column. In the log, each collapsed row carries a thin full-width
  **waveform strip**; expanding one (phone) or selecting it (desktop) swaps in
  `WaveformPlayer` (the strip is the scrub
  surface — playhead synced to the `<audio>` `currentTime` + click-to-seek, native
  transport kept below). The envelope is absolute-encoded (0..255 bar heights) and
  record-time-derived, so it's cross-clip comparable and survives the audio prune; the
  presentational `WaveformStrip` (SVG bars, played/unplayed split) is shared by both, fed
  by `parseWaveform`/`cursorX`/`seekTime` in `lib/radio.ts`.

## Deferred

**Flagged follow-ups (2026-07-02 review of the time-dock rework — discuss before acting):**

- **Drone flights should follow the time window.** The drone overlay is standalone (all
  flights at once); it should scope to the Selection window like the phone layer does
  (`/api/drone/flights` already takes `start`/`end`).
- **Auto-zoom should include enabled data layers.** The map's fitBounds covers only the
  GPS trail; when drone/phone layers are on, their bounds should extend the fit so a
  window's aerial/phone data isn't off-screen.

**Longer-standing:**

- **Time-dock leftovers** — stop-dwell-block click → zoom to its dwell (the delayed-click
  guard now makes it feasible); Trends' mobile dock collapse (picker+nav only) if vertical
  space hurts; wheel commits currently push one history entry per gesture pause (make them
  replace if ↩-unwinding feels noisy); multi-source density lanes (phone/drone/OBD ticks);
  the dock on more views (shell-level).
- **Data-layers continuation** — trail color-by (speed/elevation/
  sensor channel), sensor overlays on the map. Built onto the layer registry + the
  `timestrip.ts` density lane. New weather layers: `weather.md` *Roadmap*.
- **Rail + waterway basemap emphasis** (noted 2026-12-22, unscoped) — a basemap variant
  or toggleable overlay that foregrounds railroads and rivers/waterways. Probably
  style-only over the existing vector archive (the Protomaps schema carries rail in
  `roads` and waterway lines in `water` — unverified against the served v4 archive), so
  no new tile data; a natural row in a unified data-layers panel.
- **Trends continuation** — true multi-axis (>2 units) / per-series axis assignment
  beyond unit-grouping; server-side preset persistence (a small table) only if syncing
  presets across devices proves worth it. Known benign quirk: a TimePicker window change
  mid-zoom doesn't clear the zoom-out stack, so "Zoom out" can step to a pre-zoom window
  rather than the manually-picked one (every restored window is still valid; clearing on
  a foreign picker change is awkward because the live tick mutates `range`).
- **Systems/Sensors polish** — the nine-tab phone bar ellipsizes the longest labels
  (Systems ≈ −14 px, Places/Trends −3–5 px) at ≤ ~390 px wide; icons stay, no layout
  break, and wider phones don't clip — a font-size nudge or icon-only-under-threshold if
  it bothers on-device. The Systems **Data tile** shows static text (a live freshness dot
  would need a `/api/data/status` poll). Sensors sparklines use a fixed 12 h window (a
  6h/24h/7d span toggle if wanted).
- **Annotation continuation** — annotation *types* (campsite / fuel / scenic / repair); and
  **stops → annotations** — promoting a processor `kind='stop'` / `track_events` stop to a
  curated annotation (deferred from the denoise work; see `.claude/modules/processor.md`).
  (The old Marks panel — persisted live start/end range construction — was removed
  2026-07-18; the timestrip's drag-to-zoom + Create Range replaced that workflow.) *(Window
  **energy** from Victron is the remaining Inspect stat, deferred until the
  power-integration endpoint lands.)*
- **Drive continuation** — SSE transport (replace the 1 Hz poll with a gpsd-bridged
  5 Hz stream if interpolation isn't smooth enough on the road); dark/night map style
  variant; road-name readout (query vector-tile features under the puck); parked/
  low-speed heading from the IMU compass (`plans/motion-imu-plan.md` Phase 1 — the
  v1 answer is the speed gate); annotation destinations (resolve a time range to a
  representative point — annotations have no coordinates, deferred until missed).
- **Drive readability ideas** (noted 2026-12-22, unscoped) — (1) street names near the
  van render larger than those further out, so the roads you are about to reach are
  readable at a glance; (2) Drive label text goes up overall (today's
  `setLabelScale(LABEL_SCALE)` is too small); (3) more POI icons at low speed / close
  zoom, so pulling into a town starts surfacing what is around (the label-density
  offset is a fixed setting today, not speed-aware).
- Richer trail rendering (direction chevrons, head dot); per-annotation elevation/speed
  charts.
