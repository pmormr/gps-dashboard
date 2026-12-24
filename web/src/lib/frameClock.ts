/**
 * The frame clock — pure time math for layers that draw one frame per instant.
 *
 * A clocked layer (radar, temperature, snow…) exposes its sorted frame
 * instants, a nominal cadence and a `maxAge`; the playhead is an instant `t`
 * inside the selection window. Everything here answers "which frame is true
 * at `t`, and where are the holes" with no stores, fetches or MapLibre, so
 * the rules in .claude/modules/frontend.md (T1, T2, T4) are table-testable.
 * All instants are epoch-ms; frame lists are ascending.
 */

/** A clocked layer's time contract. */
export interface ClockLayer {
  id: string
  /** Frame instants, ascending. */
  frames: readonly number[]
  /** Nominal spacing between frames. */
  cadenceMs: number
  /** How long a frame stays true after its instant. */
  maxAgeMs: number
}

/** How long a frame stays true: one span for every frame, or a span per frame. */
export type MaxAge = number | ((frame: number) => number)

/** The max age that applies to one frame. */
function ageOf(maxAge: MaxAge, frame: number): number {
  return typeof maxAge === 'number' ? maxAge : maxAge(frame)
}

/** A closed time interval. */
export interface Span {
  from: number
  to: number
}

/** Index of the newest frame at or before `t`, or -1 when none is. */
function floorIndex(frames: readonly number[], t: number): number {
  let lo = 0
  let hi = frames.length
  while (lo < hi) {
    const mid = (lo + hi) >> 1
    if (frames[mid] <= t) lo = mid + 1
    else hi = mid
  }
  return lo - 1
}

/**
 * The frame answering "what was true at `t`": the newest frame at or before
 * `t`, provided `t` is within that frame's max age of it. Strict by design —
 * a hole in the data resolves to nothing rather than a stale frame.
 *
 * @param frames Frame instants, ascending.
 * @param t The playhead instant.
 * @param maxAge How long a frame stays true.
 * @returns The frame instant, or null inside a gap (or before the first frame).
 */
export function resolveFrame(frames: readonly number[], t: number, maxAge: MaxAge): number | null {
  const i = floorIndex(frames, t)
  if (i < 0) return null
  return t - frames[i] <= ageOf(maxAge, frames[i]) ? frames[i] : null
}

/**
 * The live-mode frame: the newest one at or before now, however old.
 * Off-grid, a stale-but-labelled frame beats a blank map — the one exception
 * to {@link resolveFrame}'s strictness. Frames *after* now (a forecast's) are
 * never the live frame: they are reached by moving the playhead.
 *
 * @param frames Frame instants, ascending.
 * @param now The live instant.
 * @returns The newest frame instant not after `now`, or null when there is none.
 */
export function newestFrame(frames: readonly number[], now: number): number | null {
  const i = floorIndex(frames, now)
  return i < 0 ? null : frames[i]
}

/**
 * The frame a layer draws for the clock's state: {@link newestFrame} while
 * live, {@link resolveFrame} otherwise.
 *
 * @param frames Frame instants, ascending.
 * @param t The playhead instant (now, while live).
 * @param maxAge How long a frame stays true.
 * @param live Whether the window follows now with the playhead parked at it.
 * @returns The frame instant to show, or null for nothing.
 */
export function frameAt(
  frames: readonly number[],
  t: number,
  maxAge: MaxAge,
  live: boolean,
): number | null {
  return live ? newestFrame(frames, t) : resolveFrame(frames, t, maxAge)
}

/** An observed frame list continued by a forecast's. */
export interface MergedFrames {
  /** Observed frames, then the forecast frames after the newest of them. */
  frames: number[]
  /** The first forecast frame's instant, or null when none made it in. */
  forecastFrom: number | null
}

/**
 * One layer from two archives (.claude/modules/frontend.md T3): what was
 * observed, continued by what is forecast. Observation wins wherever it
 * exists — a forecast frame is kept only after the newest observed one.
 *
 * @param observed Observed frame instants, ascending.
 * @param forecast Forecast frame instants (valid times), ascending.
 */
export function mergeForecast(
  observed: readonly number[],
  forecast: readonly number[],
): MergedFrames {
  const newest = observed.length ? observed[observed.length - 1] : -Infinity
  const ahead = forecast.filter((f) => f > newest)
  return { frames: [...observed, ...ahead], forecastFrom: ahead.length ? ahead[0] : null }
}

/**
 * The max age of a row merged from two archives: each frame keeps the max age
 * of the archive it came from. One span for the whole row would have to be
 * the longer of the two (a forecast's far end is sparse), and a hole in the
 * observed frames shorter than that would draw a stale frame instead of
 * reading as a gap.
 *
 * @param observedMs The observed archive's max age.
 * @param forecastMs The forecast archive's max age.
 * @param forecastFrom The first forecast frame's instant, or null when the
 *   row has none.
 * @returns The row's max age, per frame.
 */
export function mergedMaxAge(
  observedMs: number,
  forecastMs: number,
  forecastFrom: number | null,
): MaxAge {
  if (forecastFrom == null) return observedMs
  return (frame) => (frame >= forecastFrom ? forecastMs : observedMs)
}

/**
 * Index of the frame nearest an instant — where a layer's loaded
 * neighborhood centers, including inside a gap where nothing resolves.
 *
 * @param frames Frame instants, ascending (non-empty).
 * @param t The playhead instant.
 * @returns The nearest frame's index (0 for an empty list).
 */
export function nearestIndex(frames: readonly number[], t: number): number {
  const before = floorIndex(frames, t)
  if (before < 0) return 0
  const after = before + 1
  if (after >= frames.length) return before
  return t - frames[before] <= frames[after] - t ? before : after
}

/**
 * The layer the clock steps by: the finest cadence among layers that have a
 * frame inside the window. Ties keep the first listed.
 *
 * @param layers The enabled clocked layers.
 * @param window The selection window.
 * @returns The lead layer, or null when no layer has a frame in the window.
 */
export function leadLayer(layers: readonly ClockLayer[], window: Span): ClockLayer | null {
  let lead: ClockLayer | null = null
  for (const layer of layers) {
    const i = floorIndex(layer.frames, window.to)
    if (i < 0 || layer.frames[i] < window.from) continue
    if (!lead || layer.cadenceMs < lead.cadenceMs) lead = layer
  }
  return lead
}

/**
 * The instant one step from `t` along a frame list, kept inside the window.
 *
 * @param frames The lead layer's frame instants, ascending.
 * @param t The playhead instant.
 * @param dir -1 for the previous frame, 1 for the next.
 * @param window The selection window.
 * @returns The neighbouring frame instant, or null at the window's edge.
 */
export function stepInstant(
  frames: readonly number[],
  t: number,
  dir: -1 | 1,
  window: Span,
): number | null {
  const at = floorIndex(frames, t)
  // Stepping back from between frames lands on the frame under the playhead.
  const i = dir === 1 ? at + 1 : frames[at] === t ? at - 1 : at
  const next = frames[i]
  if (next == null || next < window.from || next > window.to) return null
  return next
}

/**
 * The first frame instant inside the window — where a loop restarts.
 *
 * @param frames Frame instants, ascending.
 * @param window The selection window.
 * @returns The earliest in-window frame, or null when there is none.
 */
export function firstInWindow(frames: readonly number[], window: Span): number | null {
  const i = floorIndex(frames, window.from - 1) + 1
  const first = frames[i]
  return first != null && first <= window.to ? first : null
}

/**
 * The instant one step from `t` across every enabled layer (T4).
 *
 * The lead layer — the finest cadence — sets the pace wherever it has
 * coverage: its neighbouring frame is the step while that frame is within
 * the lead's max age of `t`. Where the lead runs out (radar has no frames
 * after now; a forecast does), the step is the nearest frame of any layer in
 * that direction, so the playhead keeps moving through the others.
 *
 * @param layers The enabled clocked layers.
 * @param t The playhead instant.
 * @param dir -1 for the previous frame, 1 for the next.
 * @param window The window.
 * @returns The instant to move to, or null at the edge of every layer.
 */
export function stepTarget(
  layers: readonly ClockLayer[],
  t: number,
  dir: -1 | 1,
  window: Span,
): number | null {
  const lead = leadLayer(layers, window)
  if (!lead) return null
  const viaLead = stepInstant(lead.frames, t, dir, window)
  if (viaLead != null && Math.abs(viaLead - t) <= lead.maxAgeMs) return viaLead
  let nearest: number | null = null
  for (const layer of layers) {
    const next = stepInstant(layer.frames, t, dir, window)
    if (next != null && (nearest == null || Math.abs(next - t) < Math.abs(nearest - t))) {
      nearest = next
    }
  }
  return nearest
}

/**
 * The instant a playback tick moves to: one step forward ({@link stepTarget}),
 * wrapping to the window's earliest frame at the end — the loop.
 *
 * @param layers The enabled clocked layers.
 * @param t The playhead instant.
 * @param window The window.
 * @returns The next instant, or null when no layer has a frame to play.
 */
export function nextPlayInstant(
  layers: readonly ClockLayer[],
  t: number,
  window: Span,
): number | null {
  const next = stepTarget(layers, t, 1, window)
  if (next != null) return next
  let first: number | null = null
  for (const layer of layers) {
    const start = firstInWindow(layer.frames, window)
    if (start != null && (first == null || start < first)) first = start
  }
  return first
}

/**
 * The coverage hole an instant sits in, if any.
 *
 * @param frames Frame instants, ascending.
 * @param window The selection window.
 * @param maxAge How long a frame stays true.
 * @param t The playhead instant.
 * @returns The gap containing `t`, or null when a frame covers it.
 */
export function gapAt(
  frames: readonly number[],
  window: Span,
  maxAge: MaxAge,
  t: number,
): Span | null {
  if (resolveFrame(frames, t, maxAge) != null) return null
  return coverageGaps(frames, window, maxAge).find((g) => t >= g.from && t <= g.to) ?? null
}

/**
 * The holes in a layer's coverage of a window: every sub-interval where
 * {@link resolveFrame} would return nothing. Drives the coverage lane and the
 * "no data captured" note.
 *
 * @param frames Frame instants, ascending.
 * @param window The selection window.
 * @param maxAge How long a frame stays true.
 * @returns The uncovered spans, ascending; empty when the window is covered.
 */
export function coverageGaps(frames: readonly number[], window: Span, maxAge: MaxAge): Span[] {
  const gaps: Span[] = []
  let cursor = window.from
  // Start from the frame that may already be covering the window's left edge.
  for (let i = Math.max(0, floorIndex(frames, window.from)); i < frames.length; i++) {
    const frame = frames[i]
    if (frame > window.to) break
    if (frame > cursor) gaps.push({ from: cursor, to: frame })
    cursor = Math.max(cursor, Math.min(frame + ageOf(maxAge, frame), window.to))
  }
  if (cursor < window.to) gaps.push({ from: cursor, to: window.to })
  return gaps
}
