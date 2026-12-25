/**
 * Map façade. One maplibregl.Map drives the whole
 * view; this module is the only place that touches MapLibre directly. The public
 * API (`init`, `showTrack`, …) is the contract the Svelte chrome + the Selection
 * store depend on — keep it stable.
 *
 * Basemaps swap via map.setStyle(); overlays (track, annotation ranges, terrain
 * DEM sources, setTerrain) are re-installed on every style load by an idempotent
 * handler, since setStyle drops everything not in the new style. Markers are DOM
 * (maplibregl.Marker) and survive style swaps, so they're managed separately.
 *
 * In the SPA the instance is kept alive across routes (see mapHost.ts) — the map
 * is mounted once and re-parented, never re-created.
 */

import maplibregl from 'maplibre-gl'
import 'maplibre-gl/dist/maplibre-gl.css'
import type { Feature, FeatureCollection, LineString, Point } from 'geojson'
import type { GeoJSONSource, Map as MlMap, Marker, Popup } from 'maplibre-gl'
import { FetchSource, PMTiles, Protocol } from 'pmtiles'

import {
  BASEMAP_SOURCE,
  BORDER_LAYER_IDS,
  borderLayers,
  BORDERS_SOURCE,
  BORDERS_SOURCE_SPEC,
} from './borders'
import {
  emptyFC,
  escapeHtml,
  fmtAltitude,
  fmtDate,
  fmtDurationSecs,
  fmtTime,
  trailFC,
  type TrackGap,
} from './geo'
import { type BasemapTheme, DARK_THEMES } from './labels'
import { type BaseLayer, loadStylePrefs, mapGround } from './mapPrefs'
import { prefetchTiles } from './prefetch'

/**
 * The three.js elevated-data overlay (drone tracks float at MSL altitude). It's a
 * separate imperative island (overlay3d.ts) wired in via `setOverlay3D` so map.ts
 * doesn't depend on three; null until the drone controller lazy-imports and wires it.
 */
export interface Overlay3DLine {
  coords: [number, number, number][]
  color?: string
  opacity?: number
  width?: number
  meta?: unknown
}
export interface Overlay3DApi {
  installLayer(map: MlMap): void
  setLines(groupId: string, lines: Overlay3DLine[], opts?: { color?: string; opacity?: number; width?: number }): void
  clear(groupId: string): void
  pick(px: number, py: number): { meta: unknown; lngLat: [number, number] } | null
  setExaggeration(k: number): void
}
let overlay3d: Overlay3DApi | null = null
/** Register the three.js overlay (called by overlay3d.ts once it's imported). */
export function setOverlay3D(impl: Overlay3DApi): void {
  overlay3d = impl
}

/** A drone flight as returned by /api/drone/flights. */
export interface DroneFlight {
  model: string
  model_code: string
  media_path?: string
  source_name?: string
  first_fix_utc: string
  last_fix_utc: string
  n_points: number
  points?: { lon: number; lat: number; abs_alt: number | null }[]
}

/** The popup payload carried on each drone line via Overlay3D `meta`. */
interface DroneMeta {
  model: string
  model_code: string
  media_path: string
  source_name: string
  first_fix_utc: string
  last_fix_utc: string
  n_points: number
  alt_min: number | null
  alt_max: number | null
}

/** A point shown on the trail (the relevant subset of geo.TrackPoint). */
interface MapPoint {
  lat: number
  lon: number
  timestamp: string
  kind?: string
  n_raw?: number
  dwell_start?: string | null
  dwell_end?: string | null
}

// Raster tile layers proxied/cached by Flask (mirrors the raster entries in
// api/tile_layers.py). The OSM basemap is vector (served at /tiles/osm.pmtiles),
// so USGS is the only raster layer left here.
const TILE_LAYERS: Record<string, { label: string; attribution: string; maxzoom: number }> = {
  usgs: {
    label: 'USGS Topo',
    attribution: '<a href="https://www.usgs.gov/">USGS</a> The National Map',
    maxzoom: 16,
  },
}

const VECTOR_ATTRIBUTION =
  '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors, ' +
  '<a href="https://protomaps.com">Protomaps</a>'
const TERRAIN_ATTRIBUTION =
  '<a href="https://github.com/tilezen/joerd">Mapzen</a> / USGS NED (terrain)'

// Single immutable terrain DEM archive, byte-ranged by pmtiles.js. Same URL feeds
// two raster-dem sources (mesh + hillshade); sharing one source between setTerrain
// and a hillshade layer degrades rendering, so they stay separate.
const TERRAIN_PMTILES_URL = 'pmtiles://' + location.origin + '/tiles/terrain.pmtiles'

function rasterTileUrl(layer: string, refresh: boolean): string {
  return `/tiles/${layer}/{z}/{x}/{y}.png` + (refresh ? '?refresh=1' : '')
}

// Register the pmtiles:// protocol once for the MapLibre instance. The wrapper
// instruments weather-frame tile reads (URL-filtered so osm/terrain stay
// uncounted): in-flight count + cumulative decoded-payload tiles/bytes, pushed
// to subscribers so the control bar can show what a pan/zoom is actually
// costing on a slow link. 'json' requests (the per-archive TileJSON
// resolution) aren't tiles and are skipped.
export interface DeckLoadStats {
  pending: number
  tiles: number
  bytes: number
}
const deckLoadStats: DeckLoadStats = { pending: 0, tiles: 0, bytes: 0 }
const deckLoadCbs = new Set<(stats: DeckLoadStats) => void>()
let deckLoadNotifyTimer: ReturnType<typeof setTimeout> | null = null
// Coalesce notification bursts (hundreds of tile events per gesture) to ~10 Hz.
function notifyDeckLoad(): void {
  if (deckLoadNotifyTimer) return
  deckLoadNotifyTimer = setTimeout(() => {
    deckLoadNotifyTimer = null
    deckLoadCbs.forEach((cb) => cb({ ...deckLoadStats }))
  }, 100)
}
// Per-frame in-flight counters, keyed by the layer id and frame ts in the
// archive URL — the truthful tile-residency signal (map.isSourceLoaded() lies
// for these sources). A frame's reads draining to 0 fires onFrameDrained,
// which the swap machinery uses to complete a pending swap the moment its
// target's viewport tiles have landed — instead of waiting out an idle event
// a busy playback loop can starve on a slow link.
const framePending = new Map<string, Map<number, number>>()
let onFrameDrained: ((layer: string, frame: number) => void) | null = null
const WEATHER_FRAME_RE = /\/tiles\/weather\/([a-z0-9_]+)\/(\d+)\.pmtiles/
interface FrameRef {
  layer: string
  frame: number
}
function frameRefOf(url: string): FrameRef | null {
  const m = WEATHER_FRAME_RE.exec(url)
  return m ? { layer: m[1], frame: Number(m[2]) } : null
}
/** Whether a frame still has tile reads in flight. */
function hasPendingReads(layer: string, frame: number): boolean {
  return (framePending.get(layer)?.get(frame) ?? 0) > 0
}
function frameTileStarted(ref: FrameRef | null): void {
  deckLoadStats.pending++
  if (ref) {
    let byFrame = framePending.get(ref.layer)
    if (!byFrame) framePending.set(ref.layer, (byFrame = new Map()))
    byFrame.set(ref.frame, (byFrame.get(ref.frame) ?? 0) + 1)
  }
  notifyDeckLoad()
}
function frameTileFinished(ref: FrameRef | null, bytes: number): void {
  deckLoadStats.pending = Math.max(0, deckLoadStats.pending - 1)
  if (bytes > 0) {
    deckLoadStats.tiles++
    deckLoadStats.bytes += bytes
  }
  if (ref) {
    const byFrame = framePending.get(ref.layer)
    const n = (byFrame?.get(ref.frame) ?? 1) - 1
    if (n <= 0) {
      byFrame?.delete(ref.frame)
      onFrameDrained?.(ref.layer, ref.frame)
    } else {
      byFrame?.set(ref.frame, n)
    }
  }
  notifyDeckLoad()
}
/**
 * A pmtiles fetch source that refuses a short range read.
 *
 * The browser's HTTP cache can replay a range read that was aborted
 * mid-download — full-length `Content-Length`, truncated body — and every
 * camera move or frame swap aborts reads. The truncated bytes then fail to
 * decode (a blank radar tile; ~1 read in 400 during loop playback) and, with
 * the archives served `immutable`, stay cached. A body shorter than the range
 * asked for is refetched once past the cache, which also repairs the entry.
 */
class CheckedFetchSource extends FetchSource {
  /** Read a byte range, retrying past the HTTP cache when the body comes back short. */
  override async getBytes(
    offset: number,
    length: number,
    signal?: AbortSignal,
    etag?: string,
  ): ReturnType<FetchSource['getBytes']> {
    const resp = await super.getBytes(offset, length, signal, etag)
    // The header probe at offset 0 legitimately runs past the end of an
    // archive smaller than the probe.
    if (offset === 0 || resp.data.byteLength >= length) return resp
    const fresh = await fetch(this.url, {
      signal,
      cache: 'reload',
      headers: { range: `bytes=${offset}-${offset + length - 1}` },
    })
    if (!fresh.ok) throw new Error(`Bad response code: ${fresh.status}`)
    const data = await fresh.arrayBuffer()
    if (data.byteLength < length) throw new Error(`Short range read from ${this.url}`)
    return { ...resp, data }
  }
}

const PMTILES_TILE_RE = /^pmtiles:\/\/(.+)\/\d+\/\d+\/\d+/

/** The archive URL a pmtiles:// request addresses (the protocol's own key). */
function archiveUrlOf(params: { type?: string; url: string }): string | null {
  if (params.type === 'json') return params.url.slice('pmtiles://'.length)
  return PMTILES_TILE_RE.exec(params.url)?.[1] ?? null
}

const pmtilesProtocol = new Protocol()
maplibregl.addProtocol('pmtiles', (params, abortController) => {
  // Open every archive through the checked source (the protocol would
  // otherwise create a plain FetchSource on first use).
  const archive = archiveUrlOf(params)
  if (archive && !pmtilesProtocol.get(archive)) {
    pmtilesProtocol.add(new PMTiles(new CheckedFetchSource(archive)))
  }
  const counted = params.type !== 'json' && params.url.includes('/tiles/weather/')
  const ref = counted ? frameRefOf(params.url) : null
  if (counted) frameTileStarted(ref)
  const result = pmtilesProtocol.tile(params, abortController)
  if (counted) {
    // A branch observer on the same promise: aborted/failed reads still
    // decrement pending (0 bytes), and MapLibre keeps the original rejection.
    result.then(
      (r) =>
        frameTileFinished(ref, (r as { data?: { byteLength?: number } }).data?.byteLength ?? 0),
      () => frameTileFinished(ref, 0),
    )
  }
  return result
})

/**
 * One weather raster deck — the animated frames of one frame layer (radar,
 * and each raster layer after it), keyed by the registry's layer id.
 */
interface Deck {
  /** The weather layer id (the archive path segment). */
  layer: string
  /** Frames currently loaded as raster sources. */
  frames: number[]
  /** The frame rendered at `opacity` right now. */
  shown: number | null
  /** The requested frame; swaps in once its tiles land. */
  target: number | null
  opacity: number
  /** Whether every loaded frame is visible (preloading) — see applyDeckWarm. */
  warm: boolean
  /**
   * Resident but not drawn: every frame layer invisible, sources (and their
   * cached tiles) kept — the routed view has the layer off, and showing it
   * again on the view that has it on is instant.
   */
  hidden: boolean
  swapTimer: ReturnType<typeof setTimeout> | null
}

// Fetch + patch a vector theme's style on first use (then cached). MapLibre
// rejects a root-relative sprite URL, so sprite/glyphs are absolutized against
// location.origin (portable across localhost and the LAN IP); the pmtiles
// source URL stays root-relative.
// Caches the *promise*, so the boot warm-up and the engine's first load share
// one fetch instead of both missing while it is in flight.
const vectorStyleCache = new Map<BasemapTheme, Promise<maplibregl.StyleSpecification>>()
// The unified POI icon sprite (SDF — tintable), second sprite beside the
// style's own: GL refs are 'poi:<name>' (see icons.ts).
const POI_SPRITE = '/static/vendor/basemap/sprite-poi/poi'

function loadVectorStyle(theme: BasemapTheme): Promise<maplibregl.StyleSpecification> {
  const cached = vectorStyleCache.get(theme)
  if (cached) return cached
  const loading = (async () => {
    const s = await (await fetch(`/static/vendor/basemap/style-${theme}.json`)).json()
    s.sprite = [
      { id: 'default', url: location.origin + s.sprite },
      { id: 'poi', url: location.origin + POI_SPRITE },
    ]
    s.glyphs = location.origin + s.glyphs
    return s as maplibregl.StyleSpecification
  })()
  // A failed fetch must not poison the cache — the next call retries.
  loading.catch(() => vectorStyleCache.delete(theme))
  vectorStyleCache.set(theme, loading)
  return loading
}

// The engine boots from the persisted style prefs — the same seed the `layers`
// store initialises from, so store and engine agree without a read-back.
const BOOT_PREFS = loadStylePrefs()

// Warm the boot theme so the first map mount doesn't wait on the fetch.
void loadVectorStyle(BOOT_PREFS.theme)

// Minimal style the map boots with so `map` exists synchronously; replaced by the
// real basemap as soon as its style is ready.
const BOOTSTRAP_STYLE: maplibregl.StyleSpecification = {
  version: 8,
  sources: {},
  layers: [{ id: 'bg', type: 'background', paint: { 'background-color': '#0f172a' } }],
}

// setStyle receives a deep copy so MapLibre never mutates the cached document.
function cloneStyle(doc: maplibregl.StyleSpecification): maplibregl.StyleSpecification {
  return JSON.parse(JSON.stringify(doc))
}

function buildRasterStyle(layer: string, refresh: boolean): maplibregl.StyleSpecification {
  const cfg = TILE_LAYERS[layer]
  return {
    version: 8,
    // The pin overlays reference 'poi:' icons, so the raster base carries the
    // POI sprite too (no 'default' sprite — raster has no styled symbols).
    sprite: [{ id: 'poi', url: location.origin + POI_SPRITE }],
    sources: {
      [layer]: {
        type: 'raster',
        tiles: [rasterTileUrl(layer, refresh)],
        tileSize: 256,
        maxzoom: cfg.maxzoom,
        attribution: cfg.attribution,
      },
    },
    layers: [
      { id: 'bg', type: 'background', paint: { 'background-color': '#0f172a' } },
      { id: layer, type: 'raster', source: layer },
    ],
  }
}

const TRACK_COLOR = '#ef4444'
const RANGE_COLOR = '#22d3ee'

// NWS alert polygons colored by `properties.severity`; unknown → slate.
const WARNING_SEVERITY_COLOR: maplibregl.ExpressionSpecification = [
  'match',
  ['get', 'severity'],
  'Extreme',
  '#b91c1c',
  'Severe',
  '#ef4444',
  'Moderate',
  '#f97316',
  'Minor',
  '#eab308',
  '#64748b',
]

// Per-model drone-track colors, keyed by the FC#### model_code. Keep in sync with
// the legend swatches in the Layers panel.
const DRONE_COLORS: Record<string, string> = {
  FC9313: '#a855f7', // DJI Mini 5 Pro — purple
  FC8485: '#f97316', // DJI Avata 2 — orange
  FC8671: '#ec4899', // DJI Neo — pink
}
const DRONE_DEFAULT_COLOR = '#94a3b8'

function droneColor(modelCode: string): string {
  return DRONE_COLORS[modelCode] || DRONE_DEFAULT_COLOR
}

// A stop → a Point feature carrying dwell minutes. lineFC already routes the trail
// polyline through the stop centroid; this marks the pause node on top of it.
function stopPointToFeature(p: MapPoint): Feature<Point> {
  const dwellMin =
    p.dwell_start && p.dwell_end
      ? (new Date(p.dwell_end).getTime() - new Date(p.dwell_start).getTime()) / 60000
      : 0
  return {
    type: 'Feature',
    geometry: { type: 'Point', coordinates: [p.lon, p.lat] },
    properties: { dwell_min: dwellMin, n_raw: p.n_raw || 0 },
  }
}

// One floating 3D polyline per flight for Overlay3D: [lon, lat, abs_alt] vertices
// (abs_alt is MSL, the same datum as the terrain DEM), colored by model, with the
// popup payload as `meta`. Points missing abs_alt are dropped so a gap doesn't snap
// a vertex to z=0.
function droneToLine(flight: DroneFlight): Overlay3DLine {
  const pts = (flight.points || []).filter((p) => p.abs_alt != null)
  let altMin: number | null = null
  let altMax: number | null = null
  for (const p of pts) {
    const a = p.abs_alt as number
    if (altMin == null || a < altMin) altMin = a
    if (altMax == null || a > altMax) altMax = a
  }
  const meta: DroneMeta = {
    model: flight.model,
    model_code: flight.model_code,
    media_path: flight.media_path || '',
    source_name: flight.source_name || '',
    first_fix_utc: flight.first_fix_utc,
    last_fix_utc: flight.last_fix_utc,
    n_points: flight.n_points,
    alt_min: altMin,
    alt_max: altMax,
  }
  return {
    coords: pts.map((p) => [p.lon, p.lat, p.abs_alt as number]),
    color: droneColor(flight.model_code),
    meta,
  }
}


// ── DOM marker elements (terrain-aware; clamp to ground automatically) ──

function dotElement(): HTMLDivElement {
  const el = document.createElement('div')
  el.style.cssText =
    'width:10px;height:10px;border-radius:50%;background:#3b82f6;' +
    'border:2px solid #fff;box-shadow:0 0 4px rgba(0,0,0,.5)'
  return el
}

function pinElement(): HTMLDivElement {
  const el = document.createElement('div')
  el.style.cssText =
    'width:14px;height:14px;border-radius:50% 50% 50% 0;background:#f59e0b;' +
    'border:2px solid #fff;transform:rotate(-45deg);box-shadow:0 0 4px rgba(0,0,0,.5)'
  return el
}

function puckElement(): HTMLDivElement {
  const el = document.createElement('div')
  el.className = 'map-puck'
  return el
}

/** A camera pose the Drive follow loop hard-sets each frame. */
/** A tapped basemap pois mark, decoded from the tile feature. */
export interface BasemapPoiHit {
  /** planetiler feature id (icons.ts decodes it to a tier source_id), or null. */
  featureId: number | null
  name: string | null
  kind: string | null
  lon: number
  lat: number
}

export interface CameraPose {
  lat: number
  lon: number
  bearing: number
  pitch: number
  zoom: number
}

export const MapView = (() => {
  let map: MlMap | undefined
  let currentLayer: string = BOOT_PREFS.base
  let currentTheme: BasemapTheme = BOOT_PREFS.theme
  let currentRefresh = false
  let onVectorBaseCb: ((map: MlMap) => void) | null = null

  // 3D / terrain state (driven by the 3D toggle UI; default flat 2D).
  let terrainEnabled = BOOT_PREFS.terrain
  let exaggeration = BOOT_PREFS.exaggeration

  // Overlay state, the source of truth re-applied after every style load.
  let trackData: FeatureCollection = emptyFC()
  // Drive-view breadcrumb: the raw-seeded trailing trail, live-extended.
  let breadcrumbData: FeatureCollection = emptyFC()
  let rangeFeatures: Feature<LineString>[] = []
  let stopFeatures: Feature<Point>[] = []
  let stopsVisible = true
  let bordersVisible = false
  let lastTrackPoints: MapPoint[] = []
  // Phone-history overlay: prebuilt GeoJSON (color-by-mode is baked into each
  // feature's `color` by phone.ts, so these layers are domain-free).
  let phonePathData: FeatureCollection = emptyFC()
  let phoneVisitData: FeatureCollection = emptyFC()

  // Phone live-tier overlay (OwnTracks): windowed breadcrumb + latest-fix
  // markers, colors and popups baked by phone.ts like the history overlay.
  let owntracksTrackData: FeatureCollection = emptyFC()
  let owntracksLatestData: FeatureCollection = emptyFC()
  // Places overlay: prebuilt pin GeoJSON (per-kind color baked in by
  // places.ts); clicks hand the feature's row id to the registered callback
  // (the detail sheet), keeping this layer domain-free too.
  let placeData: FeatureCollection = emptyFC()
  let placeClickCb: ((id: number) => void) | null = null
  // Basemap pois marks are tap targets too (the id bridge): a click hands the
  // decoded tile attrs to the registered callback, which resolves it to a
  // tier row (or the minimal sheet). Kept domain-free like the pin callback.
  let basemapPoiClickCb: ((hit: BasemapPoiHit) => void) | null = null
  // Search-results overlay: the Places view's pushed result set. Uniform
  // accent styling (not per-kind) so results read as "what you searched for"
  // over the browse pins; shares the place click/hover handlers (same rows,
  // same detail sheet).
  let searchData: FeatureCollection = emptyFC()
  const endpointMarkers: Marker[] = []
  const pinMarkers: Marker[] = []

  // ── Weather raster decks (animated frame layers) ──
  // One deck per frame layer id; within a deck, one raster source+layer per
  // *loaded* frame (each a per-frame PMTiles read over the registered
  // pmtiles:// protocol, like the terrain DEM) — the driver feeds a sliding
  // neighborhood of the full archive index, not every frame. The shown frame
  // is selected by raster-opacity and double-buffered: showDeckFrame sets a
  // *target*, and the previously shown frame keeps rendering until the
  // target's tiles land (idle or the fallback ceiling completes the swap), so
  // scrubbing into unloaded archive never blanks. The non-shown frames'
  // layers are only 'visible' (preloading their tiles for the loop) while the
  // camera is at rest — see applyDeckWarm. Inserted below the first symbol
  // layer so basemap labels stay legible over the frames. Re-added on every
  // style swap by reinstallOverlays.
  //
  // Warm = every frame layer visible so the whole window's tiles load. Cold
  // (during camera moves + on first load) = only the shown frame, because a
  // visible layer fetches viewport tiles on every move — ×24 frames that's
  // megabytes per pan/zoom gesture and seconds of stall on a slow LAN uplink.
  // movestart cools; the map's idle event re-warms (see decksIdleWarm).
  const decks = new Map<string, Deck>()
  // Draw order between decks: each deck's frame layers are inserted under
  // its slot's anchor (an empty, invisible layer), so a higher slot always
  // draws over a lower one however their frames come and go. A slot outlives
  // its deck, like opacity.
  const deckSlots = new Map<string, number>()
  // Opacity outlives its deck: a layer toggled off and on again (clearDeck
  // then a fresh deck) keeps the opacity the panel last set.
  const deckOpacity = new Map<string, number>()
  const DECK_DEFAULT_OPACITY = 0.8
  // Draw slots available to decks (bottom to top) — one per frame layer, with room to grow.
  const DECK_SLOTS = 8

  // Warnings overlay (vector): active NWS alert polygons, colored by severity.
  // Always-present source (empty until the Weather view pushes data), the
  // phone/places pattern. Above radar, below the labels.
  let warningsData: FeatureCollection = emptyFC()
  let warningsPopup: Popup | null = null
  // Taps on bare map (no overlay feature under the point) — what a value
  // layer answers with a reading — and the popup that reading is shown in.
  const tapCbs = new Set<(at: { lat: number; lon: number }) => void>()
  let infoPopup: Popup | null = null

  let installing = false // re-entrancy guard for reinstallOverlays
  let rangePopup: Popup | null = null
  let dronePopup: Popup | null = null
  let phonePopup: Popup | null = null
  let placePopup: Popup | null = null

  // Hover-scrub ghost dot (a DOM marker — survives style swaps) + moveend
  // subscribers (the viewport-filter toggle). Callbacks are stashed in a set so
  // consumers can subscribe before/after init; init wires the single listener.
  let ghostMarker: Marker | null = null
  const moveEndCbs = new Set<() => void>()

  // Drive-view puck (another style-swap-surviving DOM marker) + user-gesture
  // subscribers. Gesture vs program: user input carries `originalEvent` on
  // movestart, the follow loop's per-frame jumpTo doesn't — that's what lets
  // "any pan/zoom suspends follow" coexist with a camera set 60×/s.
  let puckMarker: Marker | null = null
  const userMoveCbs = new Set<() => void>()

  // Drive-view destination pin (DOM marker) + long-press subscribers (dropped-pin
  // destinations). Long-press is hand-rolled: touchstart arms a timer that a move
  // past a slop radius, a second touch, or touchend cancels; desktop gets the
  // same callback from contextmenu (right-click).
  let destMarker: Marker | null = null
  const longPressCbs = new Set<(lat: number, lon: number) => void>()
  const LONG_PRESS_MS = 600
  const LONG_PRESS_SLOP_PX = 12

  function rangeFC(): FeatureCollection {
    return { type: 'FeatureCollection', features: rangeFeatures }
  }

  function stopsFC(): FeatureCollection {
    return { type: 'FeatureCollection', features: stopFeatures }
  }

  function addMarker(
    list: Marker[],
    element: HTMLElement,
    lat: number,
    lon: number,
    anchor: 'center' | 'bottom',
    title?: string,
  ): Marker {
    if (title) element.title = title
    const m = new maplibregl.Marker({ element, anchor }).setLngLat([lon, lat]).addTo(map!)
    list.push(m)
    return m
  }

  function clearMarkers(list: Marker[]): void {
    for (const m of list) m.remove()
    list.length = 0
  }

  // ── Style / overlay lifecycle ──

  function demSource(): maplibregl.RasterDEMSourceSpecification {
    return {
      type: 'raster-dem',
      url: TERRAIN_PMTILES_URL,
      tileSize: 256,
      encoding: 'terrarium',
      maxzoom: 12,
    }
  }

  function firstSymbolLayerId(m: MlMap): string | undefined {
    const layers = m.getStyle().layers || []
    const sym = layers.find((l) => l.type === 'symbol')
    return sym ? sym.id : undefined
  }

  // Add/remove the terrain mesh + (vector-only) hillshade to match the current 3D
  // state. Idempotent: only mutates when the desired state differs.
  function applyTerrain(): void {
    if (!map) return
    const m = map
    const wantHillshade = terrainEnabled && currentLayer === 'osm'
    const hasHillshade = !!m.getLayer('hillshade')
    if (wantHillshade && !hasHillshade) {
      m.addLayer(
        {
          id: 'hillshade',
          type: 'hillshade',
          source: 'hillshade-dem',
          paint: {
            'hillshade-exaggeration': 0.5,
            'hillshade-shadow-color': '#000',
            'hillshade-highlight-color': '#fff',
          },
        },
        firstSymbolLayerId(m),
      )
    } else if (!wantHillshade && hasHillshade) {
      m.removeLayer('hillshade')
    }

    const want = terrainEnabled ? { source: 'terrain-dem', exaggeration } : null
    const cur = m.getTerrain()
    const same =
      (!want && !cur) ||
      (!!want && !!cur && cur.source === want.source && cur.exaggeration === want.exaggeration)
    if (!same) m.setTerrain(want)
  }

  // Re-add every overlay setStyle dropped. Idempotent (add-if-absent) and
  // re-entrancy-guarded, so it can run on every styledata event safely. Driven off
  // styledata (not gated on isStyleLoaded): adding sources/layers only needs the
  // style document, present once setStyle resolves; isStyleLoaded() additionally
  // waits for source tile data, which for the byte-ranged vector pmtiles source can
  // lag past style.load and dropped the overlays entirely. The try/catch tolerates a
  // too-early call; the next styledata retries idempotently.
  /** Push GeoJSON into a map source; no-op if the map or source is absent. */
  function setGeoJSON(name: string, data: FeatureCollection): void {
    ;(map?.getSource(name) as GeoJSONSource | undefined)?.setData(data)
  }

  function reinstallOverlays(): void {
    if (installing || !map) return
    const m = map
    installing = true
    try {
      if (!m.getSource('terrain-dem')) m.addSource('terrain-dem', demSource())
      if (!m.getSource('hillshade-dem')) m.addSource('hillshade-dem', demSource())

      if (!m.getSource('ann-range')) m.addSource('ann-range', { type: 'geojson', data: rangeFC() })
      if (!m.getLayer('ann-range-line')) {
        m.addLayer({
          id: 'ann-range-line',
          type: 'line',
          source: 'ann-range',
          layout: { 'line-join': 'round', 'line-cap': 'round' },
          paint: { 'line-color': RANGE_COLOR, 'line-width': 6, 'line-opacity': 0.7 },
        })
      }
      // Phone history sits under the van track (added next), so the live trail
      // stays legible on top. Line color is data-driven (per-mode) off the feature.
      if (!m.getSource('phone-track')) {
        m.addSource('phone-track', { type: 'geojson', data: phonePathData })
      }
      if (!m.getLayer('phone-track-line')) {
        m.addLayer({
          id: 'phone-track-line',
          type: 'line',
          source: 'phone-track',
          layout: { 'line-join': 'round', 'line-cap': 'round' },
          paint: { 'line-color': ['get', 'color'], 'line-width': 2.5, 'line-opacity': 0.8 },
        })
      }
      if (!m.getSource('phone-visits')) {
        m.addSource('phone-visits', { type: 'geojson', data: phoneVisitData })
      }
      if (!m.getLayer('phone-visit-circle')) {
        m.addLayer({
          id: 'phone-visit-circle',
          type: 'circle',
          source: 'phone-visits',
          paint: {
            'circle-radius': 4,
            'circle-color': ['get', 'color'],
            'circle-stroke-color': '#334155',
            'circle-stroke-width': 1,
          },
        })
      }
      // Phone live tier (OwnTracks) sits with the history layers, under the van
      // track. Dashed line separates the live breadcrumb from the solid history
      // runs; the latest-fix marker is a ringed dot sized to read as "is here".
      if (!m.getSource('owntracks-track')) {
        m.addSource('owntracks-track', { type: 'geojson', data: owntracksTrackData })
      }
      if (!m.getLayer('owntracks-track-line')) {
        m.addLayer({
          id: 'owntracks-track-line',
          type: 'line',
          source: 'owntracks-track',
          layout: { 'line-join': 'round', 'line-cap': 'round' },
          paint: {
            'line-color': ['get', 'color'],
            'line-width': 2.5,
            'line-opacity': 0.9,
            'line-dasharray': [2, 1.5],
          },
        })
      }
      if (!m.getSource('owntracks-latest')) {
        m.addSource('owntracks-latest', { type: 'geojson', data: owntracksLatestData })
      }
      if (!m.getLayer('owntracks-latest-circle')) {
        m.addLayer({
          id: 'owntracks-latest-circle',
          type: 'circle',
          source: 'owntracks-latest',
          paint: {
            'circle-radius': 7,
            'circle-color': ['get', 'color'],
            'circle-stroke-color': '#ffffff',
            'circle-stroke-width': 2,
          },
        })
      }

      if (!m.getSource('track')) m.addSource('track', { type: 'geojson', data: trackData })
      if (!m.getLayer('track-line')) {
        m.addLayer({
          id: 'track-line',
          type: 'line',
          source: 'track',
          filter: ['!=', ['get', 'gap'], true],
          layout: { 'line-join': 'round', 'line-cap': 'round' },
          paint: { 'line-color': TRACK_COLOR, 'line-width': 3, 'line-opacity': 0.85 },
        })
      }
      // Data gaps (tunnel, lost antenna): a faint dashed connector between the two
      // ends — "no data here", not a driven path.
      if (!m.getLayer('track-gap-line')) {
        m.addLayer({
          id: 'track-gap-line',
          type: 'line',
          source: 'track',
          filter: ['==', ['get', 'gap'], true],
          paint: {
            'line-color': TRACK_COLOR,
            'line-width': 2,
            'line-opacity': 0.4,
            'line-dasharray': [2, 3],
          },
        })
      }

      // Stops as a constant-size dot on the trail — a "you stopped here" node, not
      // scaled by dwell (dwell reads off the timeline block). White stroke separates
      // the dot from the same-colored track line.
      if (!m.getSource('stops')) m.addSource('stops', { type: 'geojson', data: stopsFC() })
      if (!m.getLayer('stop-circle')) {
        m.addLayer({
          id: 'stop-circle',
          type: 'circle',
          source: 'stops',
          layout: { visibility: stopsVisible ? 'visible' : 'none' },
          paint: {
            'circle-radius': 5,
            'circle-color': TRACK_COLOR,
            'circle-stroke-color': '#fff',
            'circle-stroke-width': 1.5,
          },
        })
      }

      // Drive breadcrumb above the history track/stops (the live trail is the
      // one that must stay legible while driving), below the place pins.
      // Puck-blue, vs the red history track.
      if (!m.getSource('breadcrumb')) {
        m.addSource('breadcrumb', { type: 'geojson', data: breadcrumbData })
      }
      if (!m.getLayer('breadcrumb-line')) {
        m.addLayer({
          id: 'breadcrumb-line',
          type: 'line',
          source: 'breadcrumb',
          layout: { 'line-join': 'round', 'line-cap': 'round' },
          paint: { 'line-color': '#3b82f6', 'line-width': 4, 'line-opacity': 0.85 },
        })
      }

      // Place pins sit on top of the trail — they're tap targets, and the
      // track line stays visible between them. Color is data-driven per kind.
      if (!m.getSource('places')) {
        m.addSource('places', { type: 'geojson', data: placeData })
      }
      if (!m.getLayer('place-circle')) {
        m.addLayer({
          id: 'place-circle',
          type: 'circle',
          source: 'places',
          paint: {
            'circle-radius': 9,
            'circle-color': ['get', 'color'],
            'circle-stroke-color': '#fff',
            'circle-stroke-width': 1.5,
          },
        })
      }
      // The unified icon language (icons.ts) on top of the category-colored
      // circle: SDF sprite refs baked into the feature ('poi:campsite'),
      // tinted white. Overlap allowed — the circle already marks the spot,
      // a collision-hidden glyph would read as a different (empty) pin kind.
      if (!m.getLayer('place-icon')) {
        m.addLayer({
          id: 'place-icon',
          type: 'symbol',
          source: 'places',
          layout: {
            'icon-image': ['get', 'icon'],
            'icon-size': 0.75,
            'icon-allow-overlap': true,
            'icon-ignore-placement': true,
          },
          paint: { 'icon-color': '#ffffff' },
        })
      }

      // Search results render above the browse pins: a soft halo under a
      // bigger accent dot, so the pushed result set stands out from the
      // category-colored overlay.
      if (!m.getSource('search-results')) {
        m.addSource('search-results', { type: 'geojson', data: searchData })
      }
      if (!m.getLayer('search-halo')) {
        m.addLayer({
          id: 'search-halo',
          type: 'circle',
          source: 'search-results',
          paint: {
            'circle-radius': 14,
            'circle-color': '#38bdf8',
            'circle-opacity': 0.25,
          },
        })
      }
      if (!m.getLayer('search-circle')) {
        m.addLayer({
          id: 'search-circle',
          type: 'circle',
          source: 'search-results',
          paint: {
            'circle-radius': 9,
            'circle-color': '#38bdf8',
            'circle-stroke-color': '#0c4a6e',
            'circle-stroke-width': 2,
          },
        })
      }
      if (!m.getLayer('search-icon')) {
        m.addLayer({
          id: 'search-icon',
          type: 'symbol',
          source: 'search-results',
          layout: {
            'icon-image': ['get', 'icon'],
            'icon-size': 0.75,
            'icon-allow-overlap': true,
            'icon-ignore-placement': true,
          },
          paint: { 'icon-color': '#0c4a6e' },
        })
      }

      // Weather deck frames (raster, below the labels). Re-added after a style
      // swap; the shown frame + opacity come from each deck's retained state.
      for (let slot = 0; slot < DECK_SLOTS; slot++) {
        if (!m.getLayer(deckSlotId(slot))) {
          m.addLayer(
            { id: deckSlotId(slot), type: 'background', layout: { visibility: 'none' } },
            firstSymbolLayerId(m),
          )
        }
      }
      for (const deck of decks.values()) for (const f of deck.frames) addDeckLayer(m, deck, f)

      // Borders: country + state lines over the decks, under the warnings and
      // the labels. A raster base has no basemap source, so it gets its own.
      const bordersSource = m.getSource(BASEMAP_SOURCE) ? BASEMAP_SOURCE : BORDERS_SOURCE
      if (!m.getSource(bordersSource)) m.addSource(bordersSource, BORDERS_SOURCE_SPEC)
      const ground = mapGround(currentLayer === 'osm' ? 'osm' : 'usgs', currentTheme)
      for (const layer of borderLayers(bordersSource, ground, bordersVisible)) {
        if (!m.getLayer(layer.id)) m.addLayer(layer, firstSymbolLayerId(m))
      }

      // Warnings polygons above the radar (both below labels): a faint
      // severity-colored fill under a solid outline.
      if (!m.getSource('wx-warnings')) {
        m.addSource('wx-warnings', { type: 'geojson', data: warningsData })
      }
      if (!m.getLayer('wx-warnings-fill')) {
        m.addLayer(
          {
            id: 'wx-warnings-fill',
            type: 'fill',
            source: 'wx-warnings',
            paint: { 'fill-color': WARNING_SEVERITY_COLOR, 'fill-opacity': 0.18 },
          },
          firstSymbolLayerId(m),
        )
      }
      if (!m.getLayer('wx-warnings-line')) {
        m.addLayer(
          {
            id: 'wx-warnings-line',
            type: 'line',
            source: 'wx-warnings',
            paint: { 'line-color': WARNING_SEVERITY_COLOR, 'line-width': 1.5, 'line-opacity': 0.9 },
          },
          firstSymbolLayerId(m),
        )
      }

      // Drone tracks float at abs_alt as a three.js elevated-track layer (Overlay3D),
      // re-added here since setStyle drops it; onAdd rebuilds its scene from retained
      // data. Null until overlay3d.ts is wired in.
      overlay3d?.installLayer(m)

      // Sources are fresh after a style swap — push the current data back in.
      setGeoJSON('track', trackData)
      setGeoJSON('stops', stopsFC())
      setGeoJSON('breadcrumb', breadcrumbData)
      setGeoJSON('ann-range', rangeFC())
      setGeoJSON('phone-track', phonePathData)
      setGeoJSON('phone-visits', phoneVisitData)
      setGeoJSON('owntracks-track', owntracksTrackData)
      setGeoJSON('owntracks-latest', owntracksLatestData)
      setGeoJSON('places', placeData)
      setGeoJSON('search-results', searchData)
      setGeoJSON('wx-warnings', warningsData)

      // Pitched-view tile cover: allow more distinct zoom levels on screen and a
      // larger high-pitch tile budget so the far field loads without a camera
      // nudge (no effect at pitch 0; values from the MapLibre LOD example,
      // verified to pull extra far-field detail at pitch ~78). Runs here so
      // every source — basemap, DEMs, overlays — gets the params on every
      // style (re)load.
      m.setSourceTileLodParams(4, 3)

      applyTerrain()
    } catch (e) {
      console.error('reinstallOverlays:', e)
    } finally {
      installing = false
    }
  }

  function handleStyleLoad(): void {
    reinstallOverlays()
    // setStyle replaced every layer — captured text-size originals are stale.
    labelSizeOriginals = null
    applyLabelScale()
    if (currentLayer === 'osm' && onVectorBaseCb && map) onVectorBaseCb(map)
  }

  function applyBasemap(layer: string): void {
    if (layer === 'osm') {
      const theme = currentTheme
      loadVectorStyle(theme).then((doc) => {
        // Stale-guard: the user may have switched base or theme mid-fetch.
        if (currentLayer === 'osm' && currentTheme === theme && map) map.setStyle(cloneStyle(doc))
      })
    } else if (map) {
      map.setStyle(buildRasterStyle(layer, currentRefresh))
    }
  }

  /** Swap the vector basemap theme (no-op while raster is active beyond recording it). */
  function setVectorTheme(theme: BasemapTheme): void {
    if (theme === currentTheme) return
    currentTheme = theme
    if (currentLayer === 'osm' && map) applyBasemap('osm')
  }

  // Range-name tooltip on hover. Registered once; the layer-scoped handler is a
  // no-op until the layer exists.
  function wireRangeTooltip(m: MlMap): void {
    rangePopup = new maplibregl.Popup({ closeButton: false, closeOnClick: false })
    m.on('mouseenter', 'ann-range-line', () => {
      m.getCanvas().style.cursor = 'pointer'
    })
    m.on('mousemove', 'ann-range-line', (e) => {
      const name = e.features && e.features[0] && (e.features[0].properties.name as string)
      if (name) rangePopup!.setLngLat(e.lngLat).setText(name).addTo(m)
    })
    m.on('mouseleave', 'ann-range-line', () => {
      m.getCanvas().style.cursor = ''
      rangePopup!.remove()
    })
  }

  // Click a drone track → a popup with model, time span, altitude range, media path.
  // The 3D tracks live in Overlay3D (not a MapLibre layer), so picking goes through
  // Overlay3D.pick on map-level click/mousemove.
  function dronePopupHtml(p: DroneMeta): string {
    const durMs = new Date(p.last_fix_utc).getTime() - new Date(p.first_fix_utc).getTime()
    const alt =
      p.alt_min != null && p.alt_max != null
        ? `${fmtAltitude(p.alt_min)}–${fmtAltitude(p.alt_max)} MSL`
        : '—'
    const path = p.media_path
      ? `<div class="drone-popup-path" title="${escapeHtml(p.media_path)}">${escapeHtml(p.media_path)}</div>`
      : `<div class="drone-popup-path muted">${escapeHtml(p.source_name || 'no media path')}</div>`
    return (
      `<div class="drone-popup">` +
      `<div class="drone-popup-title">` +
      `<span class="drone-popup-swatch" style="background:${droneColor(p.model_code)}"></span>` +
      `${escapeHtml(p.model)}</div>` +
      `<div class="drone-popup-meta">${fmtDate(p.first_fix_utc)} · ${fmtTime(p.first_fix_utc)} → ${fmtTime(p.last_fix_utc)} · ${fmtDurationSecs(durMs / 1000)}</div>` +
      `<div class="drone-popup-meta">Alt ${alt} · ${p.n_points} pts</div>` +
      path +
      `</div>`
    )
  }

  function wireDronePopup(m: MlMap): void {
    dronePopup = new maplibregl.Popup({ closeButton: true, closeOnClick: true, maxWidth: '300px' })
    // Light hover affordance: only touch the cursor on hit-state transitions.
    let droneHover = false
    m.on('mousemove', (e) => {
      if (!overlay3d) return
      const hit = !!overlay3d.pick(e.point.x, e.point.y)
      if (hit && !droneHover) {
        m.getCanvas().style.cursor = 'pointer'
        droneHover = true
      } else if (!hit && droneHover) {
        m.getCanvas().style.cursor = ''
        droneHover = false
      }
    })
    m.on('click', (e) => {
      if (!overlay3d) return
      const hit = overlay3d.pick(e.point.x, e.point.y)
      if (hit && hit.meta) {
        dronePopup!.setLngLat(hit.lngLat).setHTML(dronePopupHtml(hit.meta as DroneMeta)).addTo(m)
      }
    })
  }

  // Click a phone-history visit pin or a live latest-fix marker → its prebuilt
  // popup (phone.ts bakes the HTML into the feature). Layer-scoped and registered
  // once; a no-op until the layer exists, like the range tooltip.
  function wirePhonePopup(m: MlMap): void {
    phonePopup = new maplibregl.Popup({ closeButton: true, closeOnClick: true, maxWidth: '260px' })
    for (const layer of ['phone-visit-circle', 'owntracks-latest-circle']) {
      m.on('mouseenter', layer, () => {
        m.getCanvas().style.cursor = 'pointer'
      })
      m.on('mouseleave', layer, () => {
        m.getCanvas().style.cursor = ''
      })
      m.on('click', layer, (e) => {
        const feature = e.features && e.features[0]
        const html = feature && (feature.properties?.popup as string | undefined)
        if (html) phonePopup!.setLngLat(e.lngLat).setHTML(html).addTo(m)
      })
    }
  }

  // Basemap pois marks: cursor affordance + the decoded tile attrs to the
  // registered callback on click. The feature id is planetiler-encoded
  // (icons.ts decodes it to a tier source_id); name/kind ride along for the
  // unresolved-mark minimal sheet. Vector-base only (the layer doesn't exist
  // on raster; layer-scoped listeners no-op there).
  function wirePoisInteraction(m: MlMap): void {
    m.on('mouseenter', 'pois', () => {
      m.getCanvas().style.cursor = 'pointer'
    })
    m.on('mouseleave', 'pois', () => {
      m.getCanvas().style.cursor = ''
    })
    m.on('click', 'pois', (e) => {
      const f = e.features && e.features[0]
      if (!f || !basemapPoiClickCb) return
      // A pin drawn over the mark wins the tap — both layer handlers fire for
      // the same click, and the pin's sheet is the richer one.
      const pinLayers = ['place-circle', 'search-circle'].filter((l) => m.getLayer(l))
      if (pinLayers.length && m.queryRenderedFeatures(e.point, { layers: pinLayers }).length) {
        return
      }
      basemapPoiClickCb({
        featureId: typeof f.id === 'number' ? f.id : null,
        name: (f.properties?.name as string | undefined) ?? null,
        kind: (f.properties?.kind as string | undefined) ?? null,
        lon: e.lngLat.lng,
        lat: e.lngLat.lat,
      })
    })
  }

  // Place pins: name tooltip on hover, row id to the registered callback on
  // click (the detail sheet lives in Svelte). Layer-scoped and registered once; a
  // no-op until the layer exists, like the range tooltip. Search-result pins
  // carry the same row shape, so they share the handlers.
  function wirePlaceInteraction(m: MlMap): void {
    placePopup = new maplibregl.Popup({ closeButton: false, closeOnClick: false })
    for (const layer of ['place-circle', 'search-circle']) {
      m.on('mouseenter', layer, () => {
        m.getCanvas().style.cursor = 'pointer'
      })
      m.on('mousemove', layer, (e) => {
        const name = e.features && e.features[0] && (e.features[0].properties.name as string)
        if (name) placePopup!.setLngLat(e.lngLat).setText(name).addTo(m)
      })
      m.on('mouseleave', layer, () => {
        m.getCanvas().style.cursor = ''
        placePopup!.remove()
      })
      m.on('click', layer, (e) => {
        const id = e.features && e.features[0] && (e.features[0].properties.id as number)
        if (id != null && placeClickCb) placeClickCb(id)
      })
    }
  }

  // Click a warning polygon → its event, headline, and area. Layer-scoped and
  // registered once; a no-op until data lands, like the other overlay popups.
  function wireWarningsPopup(m: MlMap): void {
    warningsPopup = new maplibregl.Popup({ closeButton: true, closeOnClick: true, maxWidth: '320px' })
    m.on('mouseenter', 'wx-warnings-fill', () => {
      m.getCanvas().style.cursor = 'pointer'
    })
    m.on('mouseleave', 'wx-warnings-fill', () => {
      m.getCanvas().style.cursor = ''
    })
    m.on('click', 'wx-warnings-fill', (e) => {
      const f = e.features && e.features[0]
      if (!f) return
      const p = f.properties || {}
      const event = escapeHtml(String(p.event ?? 'Alert'))
      const headline = p.headline ? `<div class="wx-alert-headline">${escapeHtml(String(p.headline))}</div>` : ''
      const area = p.areaDesc ? `<div class="wx-alert-area">${escapeHtml(String(p.areaDesc))}</div>` : ''
      warningsPopup!
        .setLngLat(e.lngLat)
        .setHTML(`<div class="wx-alert-popup"><div class="wx-alert-event">${event}</div>${headline}${area}</div>`)
        .addTo(m)
    })
  }

  // A tap is a click that lands on no overlay feature: those have popups of
  // their own (places, visits, warnings…), and a reading under one of them
  // would stack two popups. Overlays are the geojson sources plus the
  // basemap's POI marks.
  function wireTap(m: MlMap): void {
    infoPopup = new maplibregl.Popup({ closeButton: true, closeOnClick: true, maxWidth: '240px' })
    m.on('click', (e) => {
      if (!tapCbs.size) return
      const onOverlay = m
        .queryRenderedFeatures(e.point)
        .some((f) => f.layer.id === 'pois' || m.getSource(f.source)?.type === 'geojson')
      if (onOverlay) return
      for (const cb of tapCbs) cb({ lat: e.lngLat.lat, lon: e.lngLat.lng })
    })
  }

  /** Subscribe to taps on bare map (clicks that hit no overlay feature). */
  function onTap(cb: (at: { lat: number; lon: number }) => void): void {
    tapCbs.add(cb)
  }

  /** Unsubscribe a tap callback. */
  function offTap(cb: (at: { lat: number; lon: number }) => void): void {
    tapCbs.delete(cb)
  }

  /** Show the info popup at a point (prebuilt, already-escaped HTML). */
  function showInfoPopup(at: { lat: number; lon: number }, html: string): void {
    if (map) infoPopup?.setLngLat([at.lon, at.lat]).setHTML(html).addTo(map)
  }

  /** Close the info popup. */
  function hideInfoPopup(): void {
    infoPopup?.remove()
  }

  function setRotationEnabled(on: boolean): void {
    if (!map) return
    const fns = on ? 'enable' : 'disable'
    map.dragRotate[fns]()
    map.touchPitch[fns]()
    if (on) map.touchZoomRotate.enableRotation()
    else map.touchZoomRotate.disableRotation()
  }

  // ── Weather raster decks ──

  /** The deck for a layer id, created empty on first use. */
  function deckFor(layer: string): Deck {
    let deck = decks.get(layer)
    if (!deck) {
      deck = {
        layer,
        frames: [],
        shown: null,
        target: null,
        opacity: deckOpacity.get(layer) ?? DECK_DEFAULT_OPACITY,
        warm: false,
        hidden: false,
        swapTimer: null,
      }
      decks.set(layer, deck)
    }
    return deck
  }

  function deckLayerId(deck: Deck, frame: number): string {
    return `wx-${deck.layer}-${frame}`
  }

  function deckSlotId(slot: number): string {
    return `wx-slot-${slot}`
  }

  /** The layer a deck's frames are inserted under: its slot anchor, else the labels. */
  function deckBeforeId(m: MlMap, deck: Deck): string | undefined {
    const anchor = deckSlotId(Math.min(deckSlots.get(deck.layer) ?? 0, DECK_SLOTS - 1))
    return m.getLayer(anchor) ? anchor : firstSymbolLayerId(m)
  }

  /**
   * Set a deck's draw slot (0 = bottom). Applies to frame layers added from
   * now on — call it before the deck's first frames load.
   */
  function setDeckSlot(layer: string, slot: number): void {
    deckSlots.set(layer, slot)
  }

  function deckSourceSpec(deck: Deck, frame: number): maplibregl.RasterSourceSpecification {
    return {
      type: 'raster',
      url: `pmtiles://${location.origin}/tiles/weather/${deck.layer}/${frame}.pmtiles`,
      tileSize: 256,
    }
  }

  // Frame selection is by raster-opacity, not visibility: a visible layer keeps
  // its tiles loaded regardless of paint opacity, so the loop never stutters on
  // frames it already warmed. (Selecting by visibility made a frame's tiles
  // fetch only the first time the loop reached it — several passes to fully
  // populate.) Visibility is instead the warm/cold lever (deck.warm): warm =
  // all frames preload, cold = only the shown frame fetches on camera moves.
  // raster-opacity-transition:0 (like raster-fade-duration:0) snaps the frame
  // switch instead of cross-fading two frames mid-loop. beforeId keeps the
  // frames under the basemap labels.
  function addDeckLayer(m: MlMap, deck: Deck, frame: number): void {
    const id = deckLayerId(deck, frame)
    if (!m.getSource(id)) m.addSource(id, deckSourceSpec(deck, frame))
    if (!m.getLayer(id)) {
      m.addLayer(
        {
          id,
          type: 'raster',
          source: id,
          layout: { visibility: deckLayerVisibility(deck, frame) },
          paint: {
            'raster-opacity': frame === deck.shown ? deck.opacity : 0,
            'raster-opacity-transition': { duration: 0, delay: 0 },
            'raster-fade-duration': 0,
          },
        },
        deckBeforeId(m, deck),
      )
    }
  }

  function deckLayerVisibility(deck: Deck, frame: number): 'visible' | 'none' {
    if (deck.hidden) return 'none'
    return deck.warm || frame === deck.shown || frame === deck.target ? 'visible' : 'none'
  }

  function applyDeckWarm(deck: Deck, warm: boolean): void {
    deck.warm = warm
    if (!map) return
    for (const f of deck.frames) {
      const id = deckLayerId(deck, f)
      if (map.getLayer(id)) map.setLayoutProperty(id, 'visibility', deckLayerVisibility(deck, f))
    }
  }

  /** Whether a deck's requested frame hasn't rendered yet (a hidden deck never is). */
  function deckPending(deck: Deck): boolean {
    return !deck.hidden && deck.target != null && deck.target !== deck.shown
  }

  /**
   * Hide a deck without unloading it, or bring it back. Hidden, none of its
   * layers draw or fetch; its sources stay, so un-hiding repaints from
   * resident tiles. A no-op for a layer with no deck.
   */
  function setDeckHidden(layer: string, hidden: boolean): void {
    const deck = decks.get(layer)
    if (!deck || deck.hidden === hidden) return
    deck.hidden = hidden
    // Comes back cold (shown frame only); the next idle re-warms the rest.
    applyDeckWarm(deck, false)
  }

  // Re-warm on the map's idle event — the only warm trigger. Idle means
  // nothing visible is still loading, so flipping 47 preload layers visible
  // can't contend with the shown frame's own tiles (the slow-link first-paint
  // hazard a timer-based warm races). It must fire with no delay: playback
  // ticks (150–600ms) land inside any delay window, and a "defer while a swap
  // is pending" guard on a delayed warm starves the warm forever — the deck
  // never warms and every swap pays the cold path (skipped + flashing frames).
  // Suppressed during loop playback: there the bounded lookahead primes ahead
  // of the playhead instead — a whole-deck warm burst would queue hundreds of
  // tiles in front of the very frames the loop needs next on a slow link.
  function decksIdleWarm(): void {
    if (deckPlayback) return
    for (const deck of decks.values()) {
      if (deck.hidden || !deck.frames.length || deck.warm || deckPending(deck)) continue
      applyDeckWarm(deck, true)
    }
  }

  // Loop-playback mode (set by the clock's driver): swaps prefer the per-frame
  // drain signal, the idle warm yields to the lookahead, and frames the
  // playhead has passed stay visible — by the second loop every frame swaps
  // from resident tiles. One flag for every deck: there is one clock.
  let deckPlayback = false
  function setDeckPlayback(active: boolean): void {
    deckPlayback = active
  }

  /** Whether any deck's last requested frame hasn't rendered yet — the
   * playhead's hold gate: playback advances only between landed swaps, so a
   * slow link slows the loop instead of dropping frames, however many frame
   * layers are on. */
  function deckSwapPending(): boolean {
    for (const deck of decks.values()) if (deckPending(deck)) return true
    return false
  }

  /** The weather layers (deck frames, slot anchors, warnings) bottom to top — for checks. */
  function getDeckLayerOrder(): string[] {
    return map ? map.getLayersOrder().filter((id) => id.startsWith('wx-')) : []
  }

  /** The frame a deck currently renders at its opacity (null = none landed yet). */
  function getDeckShownFrame(layer: string): number | null {
    return decks.get(layer)?.shown ?? null
  }

  /** Make upcoming loop frames' layers visible so their tiles fetch ahead of
   * the playhead (bounded lookahead — unloaded/absent layers are skipped). */
  function primeDeckFrames(layer: string, frames: number[]): void {
    const deck = decks.get(layer)
    if (!map || !deck) return
    if (deck.hidden) return
    for (const f of frames) {
      const id = deckLayerId(deck, f)
      if (map.getLayer(id) && map.getLayoutProperty(id, 'visibility') !== 'visible') {
        map.setLayoutProperty(id, 'visibility', 'visible')
      }
    }
  }

  function coolDecks(): void {
    for (const deck of decks.values()) if (deck.warm) applyDeckWarm(deck, false)
  }

  function removeDeckLayer(m: MlMap, deck: Deck, frame: number): void {
    const id = deckLayerId(deck, frame)
    if (m.getLayer(id)) m.removeLayer(id)
    if (m.getSource(id)) m.removeSource(id)
  }

  /** Load a set of frame keys as a deck's raster sources (diffs against the current set). */
  function setDeckFrames(layer: string, frames: number[]): void {
    const deck = deckFor(layer)
    const next = new Set(frames)
    const prev = deck.frames
    deck.frames = frames.slice()
    if (deck.shown != null && !next.has(deck.shown)) deck.shown = null
    if (deck.target != null && !next.has(deck.target)) deck.target = null
    if (!map) return
    for (const f of prev) if (!next.has(f)) removeDeckLayer(map, deck, f)
    for (const f of frames) if (!prev.includes(f)) addDeckLayer(map, deck, f)
    if (deckPending(deck)) {
      // A pending swap (a long scrub jump) must not fight a whole-neighborhood
      // warm for the request pool (MapLibre caps parallel image loads): cool to
      // target-only so its tiles load first — idle re-warms once it lands.
      if (deck.warm) applyDeckWarm(deck, false)
      armDeckSwap(deck)
    }
    // else: new layers start cold (shown-only) — the next idle warms them.
  }

  // Select the shown frame by opacity (see addDeckLayer): the shown frame at
  // the deck's opacity, the rest at 0. Double-buffered: a warm deck swaps
  // instantly (the frame's tiles are already resident — the playback case); a
  // cold target swaps on the map's next idle (idle can't fire while its
  // visible tiles are still loading) with a fallback timer as the ceiling, so
  // the previous frame keeps rendering instead of blanking on an archive jump.
  // NB: never gate this on map.isSourceLoaded() — it reads false indefinitely
  // for these raster sources, which silently wedged the swap forever.
  /** Request the frame a deck shows (null hides all) — the animation/scrub step. */
  function showDeckFrame(layer: string, frame: number | null): void {
    const deck = deckFor(layer)
    deck.target = frame
    if (!map) return
    if (frame == null) {
      deck.shown = null
      if (deck.swapTimer) clearTimeout(deck.swapTimer)
      deck.swapTimer = null
      for (const f of deck.frames) setDeckLayerOpacity(deck, f, 0)
      return
    }
    if (frame === deck.shown) return // cancelled jump — idle re-warms
    if (deck.hidden) return // un-hiding re-requests the frame
    const id = deckLayerId(deck, frame)
    // Not in the loaded set yet — the driver recenters the neighborhood and
    // setDeckFrames arms the swap once the layer exists.
    if (!map.getLayer(id)) return
    if (deck.warm) {
      applyDeckSwap(deck, frame)
      return
    }
    // Lookahead fast path: a frame that was already visible (primed or passed
    // on an earlier loop) with no reads in flight has its tiles resident —
    // swap now instead of waiting a round trip through drain/idle.
    const wasVisible = map.getLayoutProperty(id, 'visibility') === 'visible'
    map.setLayoutProperty(id, 'visibility', 'visible')
    if (wasVisible && !hasPendingReads(deck.layer, frame)) {
      applyDeckSwap(deck, frame)
      return
    }
    armDeckSwap(deck)
  }

  function setDeckLayerOpacity(deck: Deck, frame: number, opacity: number): void {
    if (!map) return
    const id = deckLayerId(deck, frame)
    if (map.getLayer(id)) map.setPaintProperty(id, 'raster-opacity', opacity)
  }

  function applyDeckSwap(deck: Deck, frame: number): void {
    if (deck.swapTimer) clearTimeout(deck.swapTimer)
    deck.swapTimer = null
    deck.shown = frame
    for (const f of deck.frames) setDeckLayerOpacity(deck, f, f === frame ? deck.opacity : 0)
    // A cooled swap just landed — the next idle warms the neighborhood.
  }

  // A cold swap completes on the first of three signals: the target frame's
  // tile reads draining to 0 (the per-frame instrumentation — fastest, and
  // immune to a busy loop starving the idle event), the map going idle, or a
  // generous fallback ceiling. The ceiling is wedge-proofing only — with the
  // playhead holding on pending swaps it no longer paces playback, so it can
  // afford to be long enough that it never fires on a merely-slow link.
  const DECK_SWAP_FALLBACK_MS = 2500

  function armDeckSwap(deck: Deck): void {
    if (deck.swapTimer) return
    deck.swapTimer = setTimeout(() => {
      deck.swapTimer = null
      completeDeckSwap(deck)
    }, DECK_SWAP_FALLBACK_MS)
  }

  // Drain-driven completion: when the pending target's last read lands, wait
  // one frame and re-check (a tile wave can drain before the next spawns),
  // then swap.
  onFrameDrained = (layer: string, frame: number): void => {
    const deck = decks.get(layer)
    if (!deck || frame !== deck.target || frame === deck.shown) return
    requestAnimationFrame(() => {
      if (frame !== deck.target || hasPendingReads(layer, frame)) return
      completeDeckSwap(deck)
    })
  }

  // Completes a pending swap (drain callback + idle handler + the fallback
  // timer): the target's visible tiles are done loading, or the ceiling hit.
  function completeDeckSwap(deck: Deck): void {
    if (!map || deck.target == null || !deckPending(deck)) return
    if (!map.getLayer(deckLayerId(deck, deck.target))) return
    applyDeckSwap(deck, deck.target)
  }

  /** The idle handler's half of swap completion: every deck with a pending target. */
  function completeDeckSwaps(): void {
    for (const deck of decks.values()) completeDeckSwap(deck)
  }

  /** Set a deck's opacity (0..1) — applies to its shown frame; the rest stay 0. */
  function setDeckOpacity(layer: string, opacity: number): void {
    deckOpacity.set(layer, opacity)
    const deck = decks.get(layer)
    if (!deck) return
    deck.opacity = opacity
    if (!map) return
    for (const f of deck.frames) setDeckLayerOpacity(deck, f, f === deck.shown ? opacity : 0)
  }

  /** Remove a deck's sources/layers and forget its state (the layer-off teardown). */
  function clearDeck(layer: string): void {
    const deck = decks.get(layer)
    if (!deck) return
    if (deck.swapTimer) clearTimeout(deck.swapTimer)
    if (map) for (const f of deck.frames) removeDeckLayer(map, deck, f)
    decks.delete(layer)
    if (decks.size) return
    deckPlayback = false
    // The loaded-tiles/bytes tally reads "since the frame layers came on" —
    // reset it with the last deck (pending stays: in-flight aborts decrement
    // it themselves).
    deckLoadStats.tiles = 0
    deckLoadStats.bytes = 0
    notifyDeckLoad()
  }

  /** Subscribe to deck tile-load stats (fires immediately with the current). */
  function onDeckLoad(cb: (stats: DeckLoadStats) => void): void {
    deckLoadCbs.add(cb)
    cb({ ...deckLoadStats })
  }

  /** Unsubscribe a deck tile-load stats callback. */
  function offDeckLoad(cb: (stats: DeckLoadStats) => void): void {
    deckLoadCbs.delete(cb)
  }

  /** Replace the warnings overlay with prebuilt GeoJSON (expiry-filtered upstream). */
  function setWarnings(fc: FeatureCollection): void {
    warningsData = fc
    setGeoJSON('wx-warnings', warningsData)
  }

  /** Clear the warnings overlay. */
  function clearWarnings(): void {
    warningsData = emptyFC()
    setGeoJSON('wx-warnings', warningsData)
    warningsPopup?.remove()
  }

  // ── Public API ──

  function init(container: HTMLElement | string): void {
    map = new maplibregl.Map({
      container,
      style: BOOTSTRAP_STYLE,
      center: [-98, 39], // center of US
      zoom: 4,
      // A persisted 3D preference boots pitched like the toggle leaves it.
      pitch: terrainEnabled ? 60 : 0,
      maxZoom: 20,
      maxPitch: 80,
      attributionControl: false,
    })
    map.addControl(
      new maplibregl.AttributionControl({
        compact: true,
        customAttribution: [VECTOR_ATTRIBUTION, TERRAIN_ATTRIBUTION],
      }),
    )
    // Flat + north-up unless 3D is on; the 3D toggle unlocks rotate + pitch.
    setRotationEnabled(terrainEnabled)
    map.on('styledata', reinstallOverlays)
    map.on('style.load', handleStyleLoad)
    wireRangeTooltip(map)
    wireDronePopup(map)
    wirePhonePopup(map)
    wirePlaceInteraction(map)
    wirePoisInteraction(map)
    wireWarningsPopup(map)
    wireTap(map)
    // Dispatch on a microtask: MapLibre fires moveend *synchronously* for
    // no-op camera moves (e.g. re-fitting an unchanged bounds), which would
    // run subscribers inside whatever $effect triggered the move — a
    // subscriber's read-modify-write ($state rev bump) then registers as that
    // effect's own dependency and the flush loops until Svelte aborts it.
    map.on('moveend', () => queueMicrotask(() => moveEndCbs.forEach((cb) => cb())))
    map.on('movestart', (e) => {
      if ((e as { originalEvent?: Event }).originalEvent) userMoveCbs.forEach((cb) => cb())
    })
    // Deck warm/cold: any camera move (gesture or programmatic) drops the
    // non-shown frame layers so the move only fetches one frame's tiles.
    map.on('movestart', coolDecks)
    // Deck double-buffer: a cold target swaps in once the map goes idle (its
    // visible tiles are done); armDeckSwap's fallback timer is the ceiling.
    // decksIdleWarm runs after it (registration order), so a swap that lands
    // on this idle warms the neighborhood behind it in the same tick.
    map.on('idle', completeDeckSwaps)
    map.on('idle', decksIdleWarm)
    wireLongPress(map)
    map.on('idle', idlePrefetch)
    applyBasemap(currentLayer)
  }

  // Idle-time raster prefetch: once the camera settles, warm the tiles the
  // user is likely to need next (parents for zoom-out, a ring for panning) —
  // tile math in prefetch.ts. Raster-only; each GET also lands in the Pi's
  // disk cache, so online browsing doubles as offline precache. The session
  // dedupe set keeps repeat idles at the same camera free.
  const prefetched = new Set<string>()
  function idlePrefetch(): void {
    if (!map || currentLayer === 'osm') return
    const cfg = TILE_LAYERS[currentLayer]
    const b = map.getBounds()
    // 256px raster sources load tiles one level above the display zoom
    // (rounded — MapLibre raster cover uses roundZoom), so key the parents
    // and ring to the zoom actually on screen, not the camera zoom.
    const tileZoom = Math.round(map.getZoom() + 1)
    const tiles = prefetchTiles(
      { west: b.getWest(), south: b.getSouth(), east: b.getEast(), north: b.getNorth() },
      tileZoom,
      { maxzoom: cfg.maxzoom },
    )
    if (prefetched.size > 4000) prefetched.clear()
    for (const t of tiles) {
      const key = `${currentLayer}/${t.z}/${t.x}/${t.y}`
      if (prefetched.has(key)) continue
      prefetched.add(key)
      void fetch(`/tiles/${key}.png`, { priority: 'low' }).catch(() => {})
    }
  }

  function setLayer(layer: string): void {
    if (layer === currentLayer || (layer !== 'osm' && !TILE_LAYERS[layer])) return
    currentLayer = layer
    if (map) applyBasemap(layer)
  }

  function setRefreshMode(enabled: boolean): void {
    currentRefresh = enabled
    // Refresh only applies to raster layers; the vector base is one immutable file.
    if (currentLayer !== 'osm' && map) {
      const src = map.getSource(currentLayer) as maplibregl.RasterTileSource | undefined
      if (src && src.setTiles) src.setTiles([rasterTileUrl(currentLayer, currentRefresh)])
      else applyBasemap(currentLayer)
    }
  }

  // The MapLibre map itself when the vector base is active, else null. Used by the
  // label/POI controls to drive the Protomaps style layers directly.
  function getVectorBase(): MlMap | null {
    return currentLayer === 'osm' && map ? map : null
  }

  function onVectorBase(cb: (map: MlMap) => void): void {
    onVectorBaseCb = cb
    if (currentLayer === 'osm' && map && map.isStyleLoaded()) cb(map)
  }

  // --- Label scaling (Drive readability) ---------------------------------
  // Multiplies every symbol layer's text-size on the vector base while a view
  // (Drive) wants larger labels; restore with setLabelScale(1). Raster labels
  // are baked pixels — no-op there. Survives style reloads via handleStyleLoad.
  let labelScale = 1
  let labelSizeOriginals: Map<string, number | unknown[]> | null = null

  // A zoom-driven interpolate can't be wrapped in ['*', …] (MapLibre requires
  // ['zoom'] at the top level of interpolate/step), so scale the *outputs* of
  // the expression forms the shipped style actually uses; anything else passes
  // through unscaled rather than risking an invalid expression.
  function scaleSizeValue(v: number | unknown[] | unknown, f: number): unknown {
    if (typeof v === 'number') return v * f
    if (!Array.isArray(v)) return v
    const op = v[0]
    if (op === 'interpolate') {
      return v.map((x, i) => (i >= 4 && i % 2 === 0 ? scaleSizeValue(x, f) : x))
    }
    if (op === 'step') {
      return v.map((x, i) => (i >= 2 && i % 2 === 0 ? scaleSizeValue(x, f) : x))
    }
    if (op === 'case') {
      return v.map((x, i) =>
        i > 0 && (i % 2 === 0 || i === v.length - 1) ? scaleSizeValue(x, f) : x,
      )
    }
    return v
  }

  function applyLabelScale(): void {
    const gl = getVectorBase()
    // Pre-style-load there's nothing to capture; handleStyleLoad re-runs this.
    if (!gl || !gl.isStyleLoaded() || (labelScale === 1 && !labelSizeOriginals)) return
    try {
      if (!labelSizeOriginals) {
        labelSizeOriginals = new Map()
        for (const layer of gl.getStyle().layers) {
          if (layer.type !== 'symbol') continue
          const ts = (layer as { layout?: Record<string, unknown> }).layout?.['text-size']
          if (ts != null) labelSizeOriginals.set(layer.id, ts as number | unknown[])
        }
      }
      for (const [id, original] of labelSizeOriginals) {
        gl.setLayoutProperty(
          id,
          'text-size',
          labelScale === 1 ? original : scaleSizeValue(original, labelScale),
        )
      }
      if (labelScale === 1) labelSizeOriginals = null
    } catch (e) {
      console.error('label scale:', e)
    }
  }

  function setLabelScale(factor: number): void {
    labelScale = factor
    applyLabelScale()
  }

  function showTrack(
    points: MapPoint[],
    {
      fitBounds = true,
      showEndpoints = false,
      gaps = [],
    }: { fitBounds?: boolean; showEndpoints?: boolean; gaps?: TrackGap[] } = {},
  ): void {
    clearMarkers(endpointMarkers)
    lastTrackPoints = points
    trackData = trailFC(points, gaps)
    setGeoJSON('track', trackData)
    stopFeatures = points.filter((p) => p.kind === 'stop').map(stopPointToFeature)
    setGeoJSON('stops', stopsFC())
    if (!points.length) return

    if (showEndpoints) {
      addMarker(endpointMarkers, dotElement(), points[0].lat, points[0].lon, 'center', 'Start: ' + fmtTime(points[0].timestamp))
      if (points.length > 1) {
        const last = points.at(-1)!
        addMarker(endpointMarkers, dotElement(), last.lat, last.lon, 'center', 'End: ' + fmtTime(last.timestamp))
      }
    }

    if (fitBounds) fitTo(points)
  }

  function clearTrack(): void {
    clearMarkers(endpointMarkers)
    lastTrackPoints = []
    trackData = emptyFC()
    setGeoJSON('track', trackData)
    stopFeatures = []
    setGeoJSON('stops', stopsFC())
  }

  /** Show or hide the stop dots without touching the trail (the Stops layer row). */
  function setStopsVisible(on: boolean): void {
    stopsVisible = on
    if (map?.getLayer('stop-circle')) {
      map.setLayoutProperty('stop-circle', 'visibility', on ? 'visible' : 'none')
    }
  }

  /** Show or hide the country + state lines over the weather frames (the Borders layer row). */
  function setBordersVisible(on: boolean): void {
    bordersVisible = on
    for (const id of BORDER_LAYER_IDS) {
      if (map?.getLayer(id)) map.setLayoutProperty(id, 'visibility', on ? 'visible' : 'none')
    }
  }

  function clearAnnotations(): void {
    clearMarkers(pinMarkers)
    rangeFeatures = []
    setGeoJSON('ann-range', rangeFC())
  }

  function addRangeOverlay(points: MapPoint[], name?: string): void {
    if (points.length < 2) return
    rangeFeatures.push({
      type: 'Feature',
      geometry: { type: 'LineString', coordinates: points.map((p) => [p.lon, p.lat]) },
      properties: { name: name || '' },
    })
    setGeoJSON('ann-range', rangeFC())
  }

  function addPinOverlay(lat: number, lon: number, name?: string): void {
    if (!map) return
    addMarker(pinMarkers, pinElement(), lat, lon, 'bottom', name || '')
  }

  // Replace the drone overlay with the given flights, as floating 3D tracks. Lines
  // with <2 abs_alt points are dropped inside the builder. overlay3d is lazily
  // registered (the drone toggle imports overlay3d.ts on first use), so ensure its
  // custom layer is installed before pushing data — installLayer is idempotent.
  function showDroneTracks(flights: DroneFlight[]): void {
    if (overlay3d && map) overlay3d.installLayer(map)
    overlay3d?.setLines('drone', (flights || []).map(droneToLine))
  }

  function clearDroneTracks(): void {
    if (dronePopup) dronePopup.remove()
    overlay3d?.clear('drone')
  }

  // Replace the phone-history overlay with prebuilt GeoJSON (built by phone.ts:
  // color-by-mode line runs + visit pins). Clearing is setPhoneData(empty, empty).
  function setPhoneData(pathFC: FeatureCollection, visitFC: FeatureCollection): void {
    phonePathData = pathFC
    phoneVisitData = visitFC
    if (!map) return
    setGeoJSON('phone-track', phonePathData)
    setGeoJSON('phone-visits', phoneVisitData)
    if (phoneVisitData.features.length === 0 && phonePopup) phonePopup.remove()
  }

  // Replace the phone live-tier overlay with prebuilt GeoJSON (built by phone.ts:
  // per-device breadcrumb + latest-fix markers). Clearing is empty/empty.
  function setOwntracksData(trackFC: FeatureCollection, latestFC: FeatureCollection): void {
    owntracksTrackData = trackFC
    owntracksLatestData = latestFC
    if (!map) return
    setGeoJSON('owntracks-track', owntracksTrackData)
    setGeoJSON('owntracks-latest', owntracksLatestData)
  }

  // Replace the places overlay with prebuilt pin GeoJSON (built by
  // places.ts). Clearing is setPlacesData(empty).
  function setPlacesData(fc: FeatureCollection): void {
    placeData = fc
    if (!map) return
    setGeoJSON('places', placeData)
    if (placeData.features.length === 0 && placePopup) placePopup.remove()
  }

  // Replace the search-results overlay (the Places view's pushed result set).
  // Clearing is setSearchResultsData(empty). Data is retained like the other
  // overlays, so it survives style swaps and route remounts.
  function setSearchResultsData(fc: FeatureCollection): void {
    searchData = fc
    if (!map) return
    setGeoJSON('search-results', searchData)
    if (searchData.features.length === 0 && placePopup) placePopup.remove()
  }

  /** Fit the camera to a set of coordinates (the search-results handoff). */
  function fitToCoords(coords: { lat: number; lon: number }[]): void {
    fitTo(coords)
  }

  /** Register the place-pin click handler (receives the place row id). */
  function onPlaceClick(cb: (id: number) => void): void {
    placeClickCb = cb
  }

  /** Register the basemap-mark click handler (receives the decoded tile hit). */
  function onBasemapPoiClick(cb: (hit: BasemapPoiHit) => void): void {
    basemapPoiClickCb = cb
  }

  // ── Hover-scrub ghost dot (time → space) ──

  function setGhost(lat: number, lon: number): void {
    if (!map) return
    if (!ghostMarker) {
      const el = document.createElement('div')
      el.className = 'map-ghost-dot'
      ghostMarker = new maplibregl.Marker({ element: el, anchor: 'center' })
        .setLngLat([lon, lat])
        .addTo(map)
    } else {
      ghostMarker.setLngLat([lon, lat])
    }
  }

  function clearGhost(): void {
    ghostMarker?.remove()
    ghostMarker = null
  }

  // ── Drive view: oriented puck + follow camera ──

  /** Place/update the oriented van puck. Rotation is map-aligned (heading stays
   * true under a course-up bearing); null heading points north. */
  function setPuck(lat: number, lon: number, headingDeg: number | null): void {
    if (!map) return
    if (!puckMarker) {
      puckMarker = new maplibregl.Marker({
        element: puckElement(),
        anchor: 'center',
        rotationAlignment: 'map',
        pitchAlignment: 'map',
      })
        .setLngLat([lon, lat])
        .addTo(map)
    } else {
      puckMarker.setLngLat([lon, lat])
    }
    puckMarker.setRotation(headingDeg ?? 0)
  }

  function clearPuck(): void {
    puckMarker?.remove()
    puckMarker = null
  }

  /** Place/update the Drive destination pin (another style-swap-surviving marker). */
  function setDestination(lat: number, lon: number): void {
    if (!map) return
    if (!destMarker) {
      const el = document.createElement('div')
      el.className = 'map-dest-pin'
      destMarker = new maplibregl.Marker({ element: el, anchor: 'bottom' })
        .setLngLat([lon, lat])
        .addTo(map)
    } else {
      destMarker.setLngLat([lon, lat])
    }
  }

  function clearDestination(): void {
    destMarker?.remove()
    destMarker = null
  }

  /** Subscribe to a long-press / right-click on the map (dropped-pin destinations). */
  function onLongPress(cb: (lat: number, lon: number) => void): void {
    longPressCbs.add(cb)
  }

  function offLongPress(cb: (lat: number, lon: number) => void): void {
    longPressCbs.delete(cb)
  }

  function wireLongPress(m: MlMap): void {
    let timer: ReturnType<typeof setTimeout> | null = null
    let startPoint: { x: number; y: number } | null = null
    const cancel = (): void => {
      if (timer) clearTimeout(timer)
      timer = null
      startPoint = null
    }
    m.on('touchstart', (e) => {
      if (e.originalEvent.touches.length !== 1) {
        cancel()
        return
      }
      cancel()
      startPoint = { x: e.point.x, y: e.point.y }
      const { lat, lng } = e.lngLat
      timer = setTimeout(() => {
        cancel()
        longPressCbs.forEach((cb) => cb(lat, lng))
      }, LONG_PRESS_MS)
    })
    m.on('touchmove', (e) => {
      if (!startPoint) return
      const dx = e.point.x - startPoint.x
      const dy = e.point.y - startPoint.y
      if (dx * dx + dy * dy > LONG_PRESS_SLOP_PX ** 2) cancel()
    })
    m.on('touchend', cancel)
    m.on('touchcancel', cancel)
    m.on('contextmenu', (e) => {
      if (!longPressCbs.size) return
      e.preventDefault()
      longPressCbs.forEach((cb) => cb(e.lngLat.lat, e.lngLat.lng))
    })
  }

  /** Replace the Drive breadcrumb polyline (pass [] to clear). */
  function setBreadcrumb(points: { lat: number; lon: number }[]): void {
    breadcrumbData =
      points.length < 2
        ? emptyFC()
        : {
            type: 'FeatureCollection',
            features: [
              {
                type: 'Feature',
                geometry: {
                  type: 'LineString',
                  coordinates: points.map((p) => [p.lon, p.lat]),
                },
                properties: {},
              },
            ],
          }
    setGeoJSON('breadcrumb', breadcrumbData)
  }

  function clearBreadcrumb(): void {
    setBreadcrumb([])
  }

  /** Hard-set the camera — the follow loop's per-frame move. No easing: the
   * live store already interpolates, and stacked easeTo calls fight each other. */
  function setCamera(pose: CameraPose): void {
    if (!map) return
    map.jumpTo({
      center: [pose.lon, pose.lat],
      bearing: pose.bearing,
      pitch: pose.pitch,
      zoom: pose.zoom,
    })
  }

  /** The current camera pose (per-view camera memory saves it on leave); null pre-init. */
  function getCamera(): CameraPose | null {
    if (!map) return null
    const c = map.getCenter()
    return {
      lat: c.lat,
      lon: c.lng,
      bearing: map.getBearing(),
      pitch: map.getPitch(),
      zoom: map.getZoom(),
    }
  }

  /** Jump (no animation) to a flat, north-up fit of a `[west, south, east, north]` box. */
  function fitToBox(box: readonly [number, number, number, number]): void {
    if (!map) return
    map.fitBounds(
      [
        [box[0], box[1]],
        [box[2], box[3]],
      ],
      { padding: 24, bearing: 0, pitch: 0, duration: 0 },
    )
  }

  /** Ease the camera toward a (partial) pose — view enter/leave transitions. */
  function easeCamera(pose: Partial<CameraPose> & { duration?: number }): void {
    if (!map) return
    map.easeTo({
      ...(pose.lat != null && pose.lon != null ? { center: [pose.lon, pose.lat] as [number, number] } : {}),
      ...(pose.bearing != null ? { bearing: pose.bearing } : {}),
      ...(pose.pitch != null ? { pitch: pose.pitch } : {}),
      ...(pose.zoom != null ? { zoom: pose.zoom } : {}),
      duration: pose.duration ?? 600,
    })
  }

  /** Subscribe to user-initiated camera moves (gesture-suspend for follow). */
  function onUserMove(cb: () => void): void {
    userMoveCbs.add(cb)
  }

  function offUserMove(cb: () => void): void {
    userMoveCbs.delete(cb)
  }

  /** The current viewport as an API bbox string (W,S,E,N — the places sync reads it); null pre-init. */
  function getBbox(): string | null {
    if (!map) return null
    const b = map.getBounds()
    return `${b.getWest()},${b.getSouth()},${b.getEast()},${b.getNorth()}`
  }

  /** The current zoom level; 0 pre-init. */
  function getZoom(): number {
    return map ? map.getZoom() : 0
  }

  /** The current view center; null pre-init. */
  function getCenter(): { lat: number; lon: number } | null {
    if (!map) return null
    const c = map.getCenter()
    return { lat: c.lat, lon: c.lng }
  }

  function onMoveEnd(cb: () => void): void {
    moveEndCbs.add(cb)
  }

  function offMoveEnd(cb: () => void): void {
    moveEndCbs.delete(cb)
  }

  function fitTo(points: { lat: number; lon: number }[]): void {
    if (!map || !points.length) return
    const b = new maplibregl.LngLatBounds()
    for (const p of points) b.extend([p.lon, p.lat])
    if (!b.isEmpty()) map.fitBounds(b, { padding: 24 })
  }

  function fitToTrack(): void {
    fitTo(lastTrackPoints)
  }

  function zoomTo(lat: number, lon: number, zoom = 17): void {
    if (map) map.easeTo({ center: [lon, lat], zoom, duration: 600 })
  }

  function invalidateSize(): void {
    if (map) map.resize()
  }

  // ── 3D / terrain controls ──

  function setTerrainEnabled(enabled: boolean): void {
    terrainEnabled = enabled
    if (!map) return
    setRotationEnabled(enabled)
    applyTerrain()
    // Sync the floating overlay to the current exaggeration so drone tracks match
    // the DEM the moment 3D turns on.
    overlay3d?.setExaggeration(exaggeration)
    // Turning 3D off re-flattens to the north-up 2D view.
    map.easeTo({ pitch: enabled ? 60 : 0, bearing: enabled ? map.getBearing() : 0, duration: 600 })
  }

  function setExaggeration(value: number): void {
    exaggeration = value
    if (map && terrainEnabled) applyTerrain()
    overlay3d?.setExaggeration(value)
  }

  function getTerrainEnabled(): boolean {
    return terrainEnabled
  }

  function getLayer(): string {
    return currentLayer
  }

  function getExaggeration(): number {
    return exaggeration
  }

  function isInitialized(): boolean {
    return map !== undefined
  }

  return {
    init,
    isInitialized,
    showTrack,
    clearTrack,
    setStopsVisible,
    setBordersVisible,
    fitToTrack,
    zoomTo,
    invalidateSize,
    setRefreshMode,
    setLayer,
    setVectorTheme,
    getVectorBase,
    onVectorBase,
    setLabelScale,
    clearAnnotations,
    addRangeOverlay,
    addPinOverlay,
    showDroneTracks,
    clearDroneTracks,
    setPhoneData,
    setOwntracksData,
    setPlacesData,
    setSearchResultsData,
    setDeckFrames,
    showDeckFrame,
    setDeckOpacity,
    setDeckHidden,
    setDeckPlayback,
    primeDeckFrames,
    deckSwapPending,
    setDeckSlot,
    onTap,
    offTap,
    showInfoPopup,
    hideInfoPopup,
    getDeckLayerOrder,
    getDeckShownFrame,
    clearDeck,
    onDeckLoad,
    offDeckLoad,
    setWarnings,
    clearWarnings,
    fitToCoords,
    onPlaceClick,
    onBasemapPoiClick,
    setGhost,
    clearGhost,
    setPuck,
    clearPuck,
    setDestination,
    clearDestination,
    onLongPress,
    offLongPress,
    setBreadcrumb,
    clearBreadcrumb,
    setCamera,
    getCamera,
    fitToBox,
    easeCamera,
    onUserMove,
    offUserMove,
    getBbox,
    getZoom,
    getCenter,
    onMoveEnd,
    offMoveEnd,
    setTerrainEnabled,
    setExaggeration,
    getTerrainEnabled,
    getLayer,
    getExaggeration,
  }
})()

// LAN-trusted debug handle (no auth to protect): lets an on-device console —
// or a Playwright run — poke the shared MapView directly. Three separate
// on-device radar debug sessions earned this its place.
;(window as unknown as { __vanos?: object }).__vanos = { map: MapView }

// ── Mini-map ────────────────────────────────────────────────────────────────

/**
 * A second, small MapLibre instance — the Drive compass mini-map. North-up,
 * non-interactive, fixed zoom, fed the same cached basemap styles as the
 * engine (one pmtiles protocol, one style fetch per theme). Created and
 * destroyed with the Drive view, unlike the keep-alive engine.
 */
export interface MiniMap {
  setCenter(lat: number, lon: number): void
  setZoom(zoom: number): void
  /** Follow the engine's base + theme (a vector theme, or the USGS raster). */
  setBasemap(base: BaseLayer, theme: BasemapTheme): void
  destroy(): void
}

// The basemap styles are tuned for street zooms: at a regional z4–10 the dark
// theme paints land #1f1f1f against water #31353f, 1 px #474747 highways and
// #3d3d3d state names — an empty-looking disc. The mini-map therefore keeps
// only the regional layers and repaints them for contrast. Layer ids are
// shared by all five theme files (black/white/grayscale lack landcover/pois).
const MINI_KEEP: ReadonlySet<string> = new Set([
  'background',
  'earth',
  'landcover',
  'water',
  'roads_highway',
  'roads_bridges_highway',
  'roads_major',
  'boundaries',
  'boundaries_country',
  'places_country',
  'places_region',
  'places_locality',
])
type LayerPatch = { paint?: Record<string, unknown>; layout?: Record<string, unknown> }
const MINI_HIGHWAY_WIDTH = ['interpolate', ['linear'], ['zoom'], 3, 1, 6, 2, 10, 3.5]
const MINI_MAJOR_WIDTH = ['interpolate', ['linear'], ['zoom'], 5, 0.4, 6, 0.9, 10, 2]
const MINI_LOCALITY_SIZE = ['interpolate', ['linear'], ['zoom'], 4, 11, 8, 14]
const MINI_PAINT_DARK: Readonly<Record<string, LayerPatch>> = {
  earth: { paint: { 'fill-color': '#262626' } },
  water: { paint: { 'fill-color': '#1e40af' } },
  roads_highway: { paint: { 'line-color': '#f59e0b', 'line-width': MINI_HIGHWAY_WIDTH } },
  roads_bridges_highway: { paint: { 'line-color': '#f59e0b', 'line-width': MINI_HIGHWAY_WIDTH } },
  roads_major: { paint: { 'line-color': '#a3a3a3', 'line-width': MINI_MAJOR_WIDTH } },
  boundaries_country: { paint: { 'line-color': '#e2e8f0', 'line-width': 1.4 } },
  boundaries: { paint: { 'line-color': '#94a3b8', 'line-width': 1.1 } },
  places_country: { paint: { 'text-color': '#94a3b8', 'text-halo-color': '#0f172a' } },
  places_region: {
    paint: { 'text-color': '#cbd5e1', 'text-halo-color': '#0f172a', 'text-halo-width': 1.5 },
    layout: { 'text-size': 13 },
  },
  places_locality: {
    paint: { 'text-color': '#f8fafc', 'text-halo-color': '#0f172a', 'text-halo-width': 1.5 },
    layout: { 'text-size': MINI_LOCALITY_SIZE },
  },
}
const MINI_PAINT_LIGHT: Readonly<Record<string, LayerPatch>> = {
  earth: { paint: { 'fill-color': '#f1f5f9' } },
  water: { paint: { 'fill-color': '#60a5fa' } },
  roads_highway: { paint: { 'line-color': '#d97706', 'line-width': MINI_HIGHWAY_WIDTH } },
  roads_bridges_highway: { paint: { 'line-color': '#d97706', 'line-width': MINI_HIGHWAY_WIDTH } },
  roads_major: { paint: { 'line-color': '#64748b', 'line-width': MINI_MAJOR_WIDTH } },
  boundaries_country: { paint: { 'line-color': '#0f172a', 'line-width': 1.4 } },
  boundaries: { paint: { 'line-color': '#334155', 'line-width': 1.1 } },
  places_country: { paint: { 'text-color': '#475569', 'text-halo-color': '#ffffff' } },
  places_region: {
    paint: { 'text-color': '#475569', 'text-halo-color': '#ffffff', 'text-halo-width': 1.5 },
    layout: { 'text-size': 13 },
  },
  places_locality: {
    paint: { 'text-color': '#0f172a', 'text-halo-color': '#ffffff', 'text-halo-width': 1.5 },
    layout: { 'text-size': MINI_LOCALITY_SIZE },
  },
}

/** A theme's style reduced + repainted for the regional mini-map (a fresh copy). */
export function miniMapStyle(
  doc: maplibregl.StyleSpecification,
  theme: BasemapTheme,
): maplibregl.StyleSpecification {
  const s = cloneStyle(doc)
  const patches = DARK_THEMES.has(theme) ? MINI_PAINT_DARK : MINI_PAINT_LIGHT
  for (const layer of s.layers) {
    const l = layer as { id: string; paint?: Record<string, unknown>; layout?: Record<string, unknown> }
    if (!MINI_KEEP.has(l.id)) {
      l.layout = { ...l.layout, visibility: 'none' }
      continue
    }
    const patch = patches[l.id]
    if (patch?.paint) l.paint = { ...l.paint, ...patch.paint }
    if (patch?.layout) l.layout = { ...l.layout, ...patch.layout }
  }
  return s
}

/** Build a mini-map in `container` at `zoom`; call `setBasemap` to load a style. */
export function createMiniMap(container: HTMLElement, zoom: number): MiniMap {
  const m = new maplibregl.Map({
    container,
    style: BOOTSTRAP_STYLE,
    center: [-98, 39],
    zoom,
    interactive: false,
    attributionControl: false,
    maxZoom: 20,
    // The centre jumps every frame; a tile crossfade would smear under it.
    fadeDuration: 0,
  })
  let want = ''
  let alive = true
  return {
    setCenter(lat, lon) {
      if (alive) m.setCenter([lon, lat])
    },
    setZoom(z) {
      if (alive) m.setZoom(z)
    },
    setBasemap(base, theme) {
      const key = `${base}:${theme}`
      if (key === want) return
      want = key
      if (base === 'osm') {
        loadVectorStyle(theme).then((doc) => {
          // Stale-guard: the base or theme may have changed mid-fetch.
          if (alive && want === key) m.setStyle(miniMapStyle(doc, theme))
        })
      } else {
        m.setStyle(buildRasterStyle(base, false))
      }
    },
    destroy() {
      alive = false
      m.remove()
    },
  }
}
