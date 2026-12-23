/**
 * Weather-layer helpers: the frame-neighborhood math the frame driver uses
 * (layerSync.svelte.ts), the warnings loader, and the frame labels.
 *
 * Imports no MapLibre — all map work goes through the façade — so this stays
 * a thin, testable seam and the chrome can import the labels without pulling
 * the map engine into the main bundle.
 */

import type { Feature, FeatureCollection } from 'geojson'

import { getWeatherGeojson, getWeatherHistory, type WeatherGeojson } from './api'
import type { MapView as MapViewType } from './map'

type View = typeof MapViewType

/**
 * How many frames around the playhead stay loaded as raster sources/layers.
 * Each loaded frame preloads its viewport tiles while the camera rests (the
 * warm mechanism), so the cap bounds layer count, background fetch, and GPU
 * tile textures — ~50 is the proven-comfortable load of the old full-window
 * design.
 */
export const LOADED_FRAME_CAP = 48

/** Recenter the loaded neighborhood when the playhead gets this close to its edge. */
export const RECENTER_MARGIN = 8

/**
 * How many frames ahead of the playhead get primed (made visible so their
 * tiles fetch) during loop playback. Bounded so the link serves the near
 * future first — a whole-deck warm queues hundreds of tiles in front of the
 * frame the loop needs next; frames behind the playhead stay visible, so by
 * the second loop the whole window is resident anyway.
 */
export const PLAYBACK_LOOKAHEAD = 4

/** An index range [start, end) into the frame list — the loaded neighborhood. */
export interface FrameRange {
  start: number
  end: number
}

/**
 * The loaded-neighborhood range for a playhead position: `cap` indices
 * centered on `index`, clamped to the list — the whole list when it fits.
 */
export function sliceRange(total: number, index: number, cap: number): FrameRange {
  if (total <= cap) return { start: 0, end: total }
  let start = index - Math.floor(cap / 2)
  if (start < 0) start = 0
  if (start + cap > total) start = total - cap
  return { start, end: start + cap }
}

/**
 * Whether the loaded neighborhood should recenter on the playhead: the index
 * left the range, or came within `margin` of an edge that has frames beyond it.
 */
export function needsRecenter(
  range: FrameRange,
  total: number,
  index: number,
  margin: number,
): boolean {
  if (index < range.start || index >= range.end) return true
  if (index - range.start < margin && range.start > 0) return true
  if (range.end - 1 - index < margin && range.end < total) return true
  return false
}

// Bumped by every load and clear, so a fetch that resolves after the layer
// was cleared (or reloaded) paints nothing — the phone.ts token pattern.
let warningsToken = 0

/** The result of a warnings load: the rendered set + its snapshot age. */
export interface WarningsResult {
  count: number
  fetchedAt: string | null
}

/**
 * Fetch the warnings snapshot, drop expired features, and render the rest.
 *
 * NWS zone-only alerts carry null geometry (they don't render) — the count is
 * of features that survive the expiry filter, geometry or not.
 *
 * @param view The MapView façade.
 * @param nowMs Current time (injected for testability) — features whose
 *   `expires` is at or before this are dropped.
 * @returns The rendered feature count and the snapshot's fetch time, or null
 *   when the load was superseded (nothing painted).
 */
export async function loadWarnings(view: View, nowMs: number): Promise<WarningsResult | null> {
  const mine = ++warningsToken
  const data = await getWeatherGeojson('warnings')
  if (mine !== warningsToken) return null
  const features = (data.features ?? []).filter((f) => {
    const expires = f.properties?.expires
    return !expires || Date.parse(String(expires)) > nowMs
  })
  const fc: FeatureCollection = { type: 'FeatureCollection', features }
  view.setWarnings(fc)
  return { count: features.length, fetchedAt: data.fetched_at }
}

/**
 * The alerts of a loaded history that were active at an instant.
 *
 * @param features History features, each carrying `start_ms` / `end_ms`.
 * @param t The instant (epoch-ms); an alert is active over `[start, end)`.
 */
export function alertsAt(features: readonly Feature[], t: number): Feature[] {
  return features.filter((f) => {
    const p = f.properties
    return p != null && Number(p.start_ms) <= t && t < Number(p.end_ms)
  })
}

/** An order-independent identity for a set of alerts — "did the drawn set change?". */
export function alertSetKey(features: readonly Feature[]): string {
  return features
    .map((f) => String(f.properties?.id))
    .sort()
    .join('|')
}

/**
 * Fetch the warnings active at any point inside a window — what a playhead
 * off live filters per instant ({@link alertsAt}). Paints nothing itself.
 *
 * @param fromMs Window start (epoch-ms).
 * @param toMs Window end (epoch-ms).
 * @returns The history, or null when the load was superseded.
 */
export async function loadWarningHistory(fromMs: number, toMs: number): Promise<WeatherGeojson | null> {
  const mine = ++warningsToken
  const data = await getWeatherHistory('warnings', fromMs, toMs)
  return mine === warningsToken ? data : null
}

/** Clear the warnings overlay and cancel any in-flight load. */
export function clearWarnings(view: View): void {
  warningsToken++
  view.clearWarnings()
}

/** Format a frame instant (epoch-ms) as a local HH:MM label (the playhead clock). */
export function frameTimeLabel(ms: number): string {
  return new Date(ms).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
}

/** Format a frame instant as a local date + time (older frames / archive extent). */
export function frameDateLabel(ms: number): string {
  return new Date(ms).toLocaleString([], {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  })
}

/**
 * Compact byte-count label for the tile-load readout (B → kB → MB).
 *
 * Binary units; MB keeps one decimal below 10 MB, whole numbers above — the
 * readout stays short while it climbs during a session.
 */
export function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`
  if (n < 1_048_576) return `${Math.round(n / 1024)} kB`
  const mb = n / 1_048_576
  return `${mb < 10 ? mb.toFixed(1) : Math.round(mb)} MB`
}

/**
 * A compact "how long ago" label for a frame instant, given now.
 *
 * Pure (now injected) so it's deterministic to test. Sub-minute reads "now",
 * then minutes, then hours+minutes.
 */
export function frameAgeLabel(ms: number, nowMs: number): string {
  const sec = Math.max(0, Math.round((nowMs - ms) / 1000))
  if (sec < 60) return 'now'
  const min = Math.round(sec / 60)
  if (min < 60) return `${min} min ago`
  const h = Math.floor(min / 60)
  const m = min % 60
  return m ? `${h}h ${m}m ago` : `${h}h ago`
}
