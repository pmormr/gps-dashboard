/**
 * The data-layer registry — one entry per map overlay.
 *
 * Every overlay the shared map engine can paint (the GPS track, the phone and
 * drone history, places, the weather layers, the borders) is described here once; the Data
 * layers panel, the per-view enabled sets (`stores/layers.svelte.ts`) and the
 * sync drivers (`layerSync.svelte.ts`) all read this table instead of
 * hard-coding a layer. Pure: no MapLibre, no stores, no fetches — the chrome
 * imports it without pulling the map engine into the main bundle.
 *
 * *Which* layers are on is per view, not engine-wide: each map route keeps
 * its own enabled set, so visiting Weather and coming back leaves Map as it
 * was (.claude/modules/frontend.md L1).
 */

import type { WeatherRasterMeta, WeatherVectorMeta } from './api'

/** A route rendered over the shared map engine. */
export type MapViewPath = '/map' | '/drive' | '/weather'

/** Stable layer ids — store keys, driver keys, panel row keys. */
export type LayerId =
  | 'track'
  | 'stops'
  | 'phone'
  | 'phoneLive'
  | 'drone'
  | 'places'
  | 'radar'
  | 'rain'
  | 'snow'
  | 'temp'
  | 'warnings'
  | 'borders'

/** Panel section a layer is listed under, in display order. */
export type LayerGroup = 'van' | 'history' | 'places' | 'weather' | 'reference'

/**
 * How a layer relates to time: `range` draws everything inside the selection
 * window, `frame` draws the one frame answering an instant, `viewport`
 * follows the camera, `static` ignores both.
 */
export type TimeModel = 'range' | 'frame' | 'viewport' | 'static'

/** One swatch in a layer's on-map legend chip. */
export interface LegendItem {
  label: string
  color: string
}

/**
 * A frame layer's time contract (.claude/modules/frontend.md T1). Owned by the
 * backend registry and read from `/api/weather/layers` (the `layerMeta`
 * store) — this table deliberately carries no copy.
 */
export interface LayerClock {
  /** Nominal spacing between frames. */
  cadenceMs: number
  /** How long a frame stays true after its instant — the layer's physics. */
  maxAgeMs: number
}

/** One registry entry. */
export interface LayerDef {
  id: LayerId
  label: string
  icon: string
  /** One line under the row: source + what the layer follows. */
  hint: string
  group: LayerGroup
  time: TimeModel
  /** Views whose panel offers the layer. */
  views: readonly MapViewPath[]
  /** Views where the layer starts enabled. */
  defaultOn: readonly MapViewPath[]
  /** Static legend swatches (dynamic legends are built by the chip itself). */
  legend?: readonly LegendItem[]
  /**
   * Options of one row that are separate backend archives — rain's
   * accumulation period (.claude/modules/frontend.md T5). The first is the
   * default. A layer without variants is its own archive.
   */
  variants?: readonly LayerVariant[]
  /**
   * The backend archive holding this layer's *forecast*: its frames (keyed
   * by valid time) continue the layer's own past the newest observed one, so
   * the row draws observation left of now and forecast right of it
   * (.claude/modules/frontend.md T3).
   */
  forecast?: string
}

/** How far past now a live window reaches while a forecast layer is on (T9). */
export const FORECAST_REACHES: readonly { label: string; ms: number }[] = [
  { label: 'Off', ms: 0 },
  { label: '24 h', ms: 24 * 3_600_000 },
  { label: '3 d', ms: 72 * 3_600_000 },
  { label: '7 d', ms: 168 * 3_600_000 },
]

/** One option of a layer with variants. */
export interface LayerVariant {
  key: string
  /** Chip text in the panel. */
  label: string
  /** The backend weather layer id whose frames this option draws. */
  archive: string
}

/** Panel section headings, in display order. */
export const LAYER_GROUPS: readonly { key: LayerGroup; label: string }[] = [
  { key: 'van', label: 'Van' },
  { key: 'history', label: 'History' },
  { key: 'places', label: 'Places' },
  { key: 'weather', label: 'Weather' },
  { key: 'reference', label: 'Reference' },
]

/**
 * Drone legend swatches, by airframe. Mirrors `DRONE_COLORS` in map.ts, which
 * keys the same colors by DJI model code.
 */
export const DRONE_LEGEND: readonly LegendItem[] = [
  { label: 'Mini 5 Pro', color: '#a855f7' },
  { label: 'Avata 2', color: '#f97316' },
  { label: 'Neo', color: '#ec4899' },
]

/** The registry. */
export const LAYERS: readonly LayerDef[] = [
  {
    id: 'track',
    label: 'GPS track',
    icon: '🛰',
    hint: 'The van’s trail · follows the time window',
    group: 'van',
    time: 'range',
    views: ['/map'],
    defaultOn: ['/map'],
  },
  {
    id: 'stops',
    label: 'Stops',
    icon: '⏸',
    hint: 'Dwell dots on the trail',
    group: 'van',
    time: 'range',
    views: ['/map'],
    defaultOn: ['/map'],
  },
  {
    id: 'phone',
    label: 'Phone track',
    icon: '📱',
    hint: 'Google Timeline · follows the time window · colored by mode',
    group: 'history',
    time: 'range',
    views: ['/map'],
    defaultOn: [],
  },
  {
    id: 'phoneLive',
    label: 'Phone live',
    icon: '📍',
    hint: 'OwnTracks · follows the time window · ringed dot = latest fix',
    group: 'history',
    time: 'range',
    views: ['/map'],
    defaultOn: [],
  },
  {
    id: 'drone',
    label: 'Drone flights',
    icon: '🚁',
    hint: 'Every flight, as floating 3D tracks',
    group: 'history',
    time: 'static',
    views: ['/map'],
    defaultOn: [],
    legend: DRONE_LEGEND,
  },
  {
    id: 'places',
    label: 'Places',
    icon: '🏞',
    hint: 'POIs (NPS · federal · OSM) · follows the map view · more pins as you zoom',
    group: 'places',
    time: 'viewport',
    views: ['/map'],
    defaultOn: [],
  },
  {
    id: 'radar',
    label: 'Radar',
    icon: '🌧',
    hint: 'Base reflectivity · the frame at the playhead',
    group: 'weather',
    time: 'frame',
    views: ['/map', '/weather'],
    defaultOn: ['/weather'],
  },
  {
    id: 'rain',
    label: 'Rain totals',
    icon: '💧',
    hint: 'Radar + gauge estimate · the total over the period ending at the playhead',
    group: 'weather',
    time: 'frame',
    views: ['/map', '/weather'],
    defaultOn: [],
    variants: [
      { key: '24h', label: '24 h', archive: 'rain_24h' },
      { key: '1h', label: '1 h', archive: 'rain_1h' },
      { key: '72h', label: '72 h', archive: 'rain_72h' },
    ],
  },
  {
    id: 'temp',
    label: 'Temperature',
    icon: '🌡',
    hint: 'Air temperature · observed up to now, forecast after · tap the map for a reading',
    group: 'weather',
    time: 'frame',
    views: ['/map', '/weather'],
    defaultOn: [],
    forecast: 'temp_fcst',
  },
  {
    id: 'snow',
    label: 'Snow depth',
    icon: '❄',
    hint: 'Snow on the ground · daily national analysis',
    group: 'weather',
    time: 'frame',
    views: ['/map', '/weather'],
    defaultOn: [],
  },
  {
    id: 'warnings',
    label: 'Watches & warnings',
    icon: '⚠',
    hint: 'NWS storm-based polygons · the alerts at the playhead',
    group: 'weather',
    time: 'static',
    views: ['/map', '/weather'],
    defaultOn: ['/weather'],
  },
  {
    id: 'borders',
    label: 'Borders',
    icon: '🗺',
    hint: 'Country + state lines · drawn over the weather layers',
    group: 'reference',
    time: 'static',
    views: ['/map', '/weather'],
    defaultOn: ['/weather'],
  },
]

const BY_ID = new Map<LayerId, LayerDef>(LAYERS.map((l) => [l.id, l]))

/**
 * Frame layers bottom to top: a layer later in the list draws over the ones
 * before it. Snow is ground truth under everything; temperature, a field
 * with no gaps, covers what is under it; radar, the fastest signal, stays on
 * top.
 */
const FRAME_STACK: readonly LayerId[] = ['snow', 'rain', 'temp', 'radar']

/** A frame layer's draw slot (0 = bottom). */
export function deckSlot(id: LayerId): number {
  return Math.max(0, FRAME_STACK.indexOf(id))
}

/**
 * The backend archive a layer draws from: its chosen variant's, or its own id.
 *
 * @param def The layer.
 * @param variant The chosen variant key; unknown or absent picks the default.
 */
export function archiveFor(def: LayerDef, variant?: string): string {
  if (!def.variants) return def.id
  return (def.variants.find((v) => v.key === variant) ?? def.variants[0]).archive
}

/** Whether a layer draws one frame per instant (and so has a clock and a deck). */
export function isFrameLayer(def: LayerDef): boolean {
  return def.time === 'frame'
}

/**
 * The clocks of the served registry's raster layers, by layer id.
 *
 * @param served The `/api/weather/layers` entries.
 */
export function clocksFrom(
  served: readonly (WeatherRasterMeta | WeatherVectorMeta)[],
): Record<string, LayerClock> {
  const clocks: Record<string, LayerClock> = {}
  for (const entry of served) {
    if (entry.kind === 'raster') {
      clocks[entry.id] = { cadenceMs: entry.cadence_ms, maxAgeMs: entry.max_age_ms }
    }
  }
  return clocks
}

/** Look a layer up by id. */
export function layerDef(id: LayerId): LayerDef {
  return BY_ID.get(id)!
}

/** The layers a view's panel offers, in registry order. */
export function layersFor(view: MapViewPath): LayerDef[] {
  return LAYERS.filter((l) => l.views.includes(view))
}

/** The panel sections a view shows: each non-empty group with its layers. */
export function groupedLayersFor(
  view: MapViewPath,
): { key: LayerGroup; label: string; layers: LayerDef[] }[] {
  const offered = layersFor(view)
  return LAYER_GROUPS.map((g) => ({
    ...g,
    layers: offered.filter((l) => l.group === g.key),
  })).filter((g) => g.layers.length > 0)
}

/** A view's starting enabled set. */
export function defaultEnabled(view: MapViewPath): Set<LayerId> {
  return new Set(LAYERS.filter((l) => l.defaultOn.includes(view)).map((l) => l.id))
}

/**
 * The view whose enabled set a route paints. Drive owns no set: it is the
 * Map's layers under a follow camera, so it resolves to Map's.
 */
export function layerSetView(view: MapViewPath): MapViewPath {
  return view === '/drive' ? '/map' : view
}

/**
 * A copy of `set` with one layer switched. Layers a view does not offer are
 * ignored, so a stray toggle can never enable an unsupported layer.
 */
export function withLayer(
  set: ReadonlySet<LayerId>,
  view: MapViewPath,
  id: LayerId,
  on: boolean,
): Set<LayerId> {
  const next = new Set(set)
  if (!layerDef(id).views.includes(view)) return next
  if (on) next.add(id)
  else next.delete(id)
  return next
}
