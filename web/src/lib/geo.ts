/**
 * Pure geo + formatting helpers for the map view.
 *
 * No DOM, no MapLibre — just distance/stat math, unit formatting, and the small
 * GeoJSON/HTML utilities shared by the map engine (`map.ts`), the overlay
 * controllers (`phone.ts`/`places.ts`), the timeline, and the inspect-window panel.
 */

import type { Feature, FeatureCollection, LineString } from 'geojson'

/** An empty GeoJSON FeatureCollection (the reset value for map sources). */
export function emptyFC(): FeatureCollection {
  return { type: 'FeatureCollection', features: [] }
}

/** Escape a value for interpolation into popup HTML. */
export function escapeHtml(str: unknown): string {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

/** A point from `/api/points` (the processed `track_points` tier). */
export interface TrackPoint {
  timestamp: string
  lat: number
  lon: number
  speed?: number | null
  altitude?: number | null
  kind?: string
  n_raw?: number
  importance?: number
  accuracy?: number
  dwell_start?: string | null
  dwell_end?: string | null
  radius?: number
}

/** A hole in the fix stream the van moved across (a `gap` track event). */
export interface TrackGap {
  /** Timestamp of the last fix before the hole. */
  start: string
  /** Timestamp of the first fix after it. */
  end: string
}

/**
 * The trail as GeoJSON: solid runs of consecutive points, broken wherever two
 * neighbours straddle a data gap, plus a two-point connector across each break
 * tagged `gap: true` (styled as a faint dashed "no data" line).
 *
 * The break is found by interval, not by vertex identity, so it lands between
 * whichever points survived decimation.
 *
 * Args:
 *   points: Trail points in ascending time order.
 *   gaps: Gap intervals in ascending time order.
 */
export function trailFC(
  points: Pick<TrackPoint, 'timestamp' | 'lat' | 'lon'>[],
  gaps: TrackGap[] = [],
): FeatureCollection<LineString> {
  const line = (coords: number[][], gap: boolean): Feature<LineString> => ({
    type: 'Feature',
    geometry: { type: 'LineString', coordinates: coords },
    properties: { gap },
  })
  const features: Feature<LineString>[] = []
  const spans = gaps.map((g) => [Date.parse(g.start), Date.parse(g.end)])
  let next = 0
  let run: number[][] = []
  let prevMs = -Infinity
  for (const p of points) {
    const ms = Date.parse(p.timestamp)
    const here = [p.lon, p.lat]
    // Gaps that ended before the previous point can no longer be straddled.
    while (next < spans.length && spans[next][0] < prevMs) next++
    if (run.length > 0 && next < spans.length && spans[next][1] <= ms) {
      if (run.length > 1) features.push(line(run, false))
      features.push(line([run[run.length - 1], here], true))
      run = []
    }
    run.push(here)
    prevMs = ms
  }
  if (run.length > 1) features.push(line(run, false))
  return { type: 'FeatureCollection', features }
}

/** Window stats over a set of track points. */
export interface TrackStats {
  distance: number
  maxSpeed: number | null
  avgSpeed: number | null
  elevRange: number | null
  durationMs: number
  pointCount: number
}

/** Great-circle distance between two lat/lon points, in metres. */
export function haversineMeters(lat1: number, lon1: number, lat2: number, lon2: number): number {
  const R = 6371000
  const f1 = (lat1 * Math.PI) / 180
  const f2 = (lat2 * Math.PI) / 180
  const df = ((lat2 - lat1) * Math.PI) / 180
  const dl = ((lon2 - lon1) * Math.PI) / 180
  const a = Math.sin(df / 2) ** 2 + Math.cos(f1) * Math.cos(f2) * Math.sin(dl / 2) ** 2
  return R * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a))
}

/** Initial great-circle bearing from point 1 toward point 2, degrees [0, 360). */
export function initialBearingDeg(lat1: number, lon1: number, lat2: number, lon2: number): number {
  const f1 = (lat1 * Math.PI) / 180
  const f2 = (lat2 * Math.PI) / 180
  const dl = ((lon2 - lon1) * Math.PI) / 180
  const y = Math.sin(dl) * Math.cos(f2)
  const x = Math.cos(f1) * Math.sin(f2) - Math.sin(f1) * Math.cos(f2) * Math.cos(dl)
  return ((Math.atan2(y, x) * 180) / Math.PI + 360) % 360
}

// gpsd reports Doppler-derived ground speed, which is reliable even at low speed
// unlike differencing the noisy position. Below this, the receiver is parked and
// its position wander is GPS jitter, not travel — so those segments are excluded
// from distance to stop a parked stop from inflating the total.
const SPEED_GATE_MPS = 0.5

/** Distance / speed / elevation-range / duration over an ordered track. */
export function computeStats(points: TrackPoint[]): TrackStats | null {
  if (!points.length) return null

  let distance = 0
  let elevMin: number | null = null
  let elevMax: number | null = null
  const speeds: number[] = []

  for (let i = 0; i < points.length; i++) {
    const alt = points[i].altitude
    if (alt != null) {
      if (elevMin == null || alt < elevMin) elevMin = alt
      if (elevMax == null || alt > elevMax) elevMax = alt
    }
    // Null speed (schema permits it) counts as moving so we never drop real travel.
    const sp = points[i].speed
    if (i > 0 && (sp == null || sp >= SPEED_GATE_MPS)) {
      distance += haversineMeters(points[i - 1].lat, points[i - 1].lon, points[i].lat, points[i].lon)
    }
    if (sp != null) speeds.push(sp)
  }

  const maxSpeed = speeds.length ? Math.max(...speeds) : null
  const avgSpeed = speeds.length ? speeds.reduce((a, b) => a + b, 0) / speeds.length : null
  // GPS altitude is too noisy to sum into a trustworthy cumulative gain (it scales
  // with sample count, not terrain), so report the honest min-to-max range instead.
  const elevRange = elevMin != null && elevMax != null ? elevMax - elevMin : null
  const durationMs =
    new Date(points.at(-1)!.timestamp).getTime() - new Date(points[0].timestamp).getTime()

  return { distance, maxSpeed, avgSpeed, elevRange, durationMs, pointCount: points.length }
}

/** Metres per second → miles per hour. */
export function mpsToMph(mps: number): number {
  return mps * 2.23694
}

/** Metres → feet. */
export function metersToFeet(meters: number): number {
  return meters * 3.28084
}

/** Degrees Celsius → degrees Fahrenheit. */
export function celsiusToF(c: number): number {
  return (c * 9) / 5 + 32
}

/** Format metres as miles. */
export function fmtDistance(meters: number): string {
  const miles = meters / 1609.344
  return `${miles >= 10 ? miles.toFixed(1) : miles.toFixed(2)} mi`
}

/** Format m/s as mph (— when null). */
export function fmtSpeed(mps: number | null): string {
  return mps != null ? `${mpsToMph(mps).toFixed(1)} mph` : '—'
}

/** Format metres as feet (— when null). */
export function fmtAltitude(meters: number | null): string {
  return meters != null ? `${Math.round(metersToFeet(meters))} ft` : '—'
}

/**
 * Seconds → compact 2-unit duration: the highest non-zero unit and the one
 * below it ('12d 4h', '4h 23m', '23m', '45s'). Floor-based; `null`/`undefined`
 * → '—'.
 *
 * Args:
 *   s: Duration in seconds.
 *   days: Allow a days top unit ('12d 4h'); else hours cap ('300h 5m').
 *   showSecs: Allow a seconds bottom unit ('4m 5s', '45s'); else minutes floor.
 *   padMin: Zero-pad the minutes beside an hours value ('4h 05m').
 */
export function fmtDurationSecs(
  s: number | null | undefined,
  opts: { days?: boolean; showSecs?: boolean; padMin?: boolean } = {},
): string {
  if (s == null) return '—'
  const t = Math.floor(s)
  const d = Math.floor(t / 86400)
  // Hours accumulate past 24 unless `days` peels them off into a d unit.
  const h = opts.days ? Math.floor((t % 86400) / 3600) : Math.floor(t / 3600)
  const m = Math.floor((t % 3600) / 60)
  const sec = t % 60
  const mm = opts.padMin ? String(m).padStart(2, '0') : `${m}`
  if (opts.days && d > 0) return `${d}d ${h}h`
  if (h > 0) return `${h}h ${mm}m`
  if (opts.showSecs) return m > 0 ? `${m}m ${sec}s` : `${sec}s`
  return `${m}m`
}

/** Local HH:MM for an ISO/canonical timestamp. */
export function fmtTime(isoString: string): string {
  return new Date(isoString).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
}

/** Local short date for an ISO/canonical timestamp. */
export function fmtDate(isoString: string): string {
  return new Date(isoString).toLocaleDateString([], {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
  })
}

/** Local calendar date (`YYYY-MM-DD`) offset by `offsetDays` from today. */
export function localDate(offsetDays: number): string {
  const d = new Date()
  d.setDate(d.getDate() + offsetDays)
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

/**
 * The loaded track point nearest a moment — a linear scan, for the one-shot
 * lookups (annotation pins, a clicked annotation's recentre).
 *
 * @param points The loaded window's points.
 * @param when The moment to match.
 * @returns The nearest point, or null when none are loaded.
 */
export function nearestByTime(points: TrackPoint[], when: Date): TrackPoint | null {
  if (!points.length) return null
  const target = when.getTime()
  let best = points[0]
  let bestDiff = Math.abs(new Date(best.timestamp).getTime() - target)
  for (const p of points) {
    const d = Math.abs(new Date(p.timestamp).getTime() - target)
    if (d < bestDiff) {
      best = p
      bestDiff = d
    }
  }
  return best
}
