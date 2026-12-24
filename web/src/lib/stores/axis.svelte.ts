/**
 * Time axes — a selection window, the playhead inside it, and the frame
 * lists of the frame layers drawn against it.
 *
 * A window is per view (.claude/modules/frontend.md T8): Map and Trends share
 * the global Selection, while the Weather preset holds its own (trailing 6 h,
 * live) so a visit there neither clobbers Map's window nor shows radar for
 * last month. Each axis carries one playhead and the frame index its enabled
 * frame layers loaded for the window — the frame driver writes it, the dock's
 * playhead bar and the clock read it.
 */

import {
  type ClockLayer,
  coverageGaps,
  frameAt,
  gapAt,
  type MaxAge,
  mergedMaxAge,
  nextPlayInstant,
  type Span,
  stepTarget,
} from '../frameClock'
import {
  isFrameLayer,
  type LayerClock,
  LAYERS,
  type LayerDef,
  type LayerId,
  type MapViewPath,
} from '../layerRegistry'
import { layerMeta } from './layerMeta.svelte'
import { layers } from './layers.svelte'
import { PlayheadStore } from './playhead.svelte'
import { selection, SelectionStore } from './selection.svelte'

/** The Weather preset's window: long enough for a loop, short enough to load fast. */
const WEATHER_WINDOW_MS = 6 * 60 * 60 * 1000

/**
 * A frame layer's clock: its archive's served one, widened by its forecast
 * archive's when it has one. The finer cadence steps the playhead; the longer
 * max age bounds a step and how far back the frame index reaches. Which frame
 * is true at an instant is decided per frame — see `TimeAxis.maxAgeOf`.
 * Undefined until the served registry has loaded.
 */
export function layerClock(def: LayerDef): LayerClock | undefined {
  const own = layerMeta.clockOf(layers.archiveOf(def.id))
  const ahead = def.forecast ? layerMeta.clockOf(def.forecast) : undefined
  if (!own || !ahead) return own
  return {
    cadenceMs: Math.min(own.cadenceMs, ahead.cadenceMs),
    maxAgeMs: Math.max(own.maxAgeMs, ahead.maxAgeMs),
  }
}

/** What a frame layer is doing at the playhead. */
export type FrameStatus =
  | { kind: 'loading' }
  | { kind: 'failed' }
  | { kind: 'empty' }
  | { kind: 'shown'; frame: number }
  | { kind: 'gap'; gap: Span | null }

export class TimeAxis {
  readonly playhead = new PlayheadStore()

  /** Frame instants per frame layer (ascending) — absent until first loaded. */
  private frames = $state<Partial<Record<LayerId, number[]>>>({})
  /** Layers whose last frame-index fetch failed. */
  private failed = $state<Partial<Record<LayerId, boolean>>>({})

  /** Where each merged layer's forecast frames begin (absent = none loaded). */
  private forecastFrom = $state<Partial<Record<LayerId, number>>>({})

  /**
   * @param selection The window this axis's playhead lives in.
   * @param view The map view whose enabled layers decide the forecast reach.
   */
  constructor(
    readonly selection: SelectionStore,
    private readonly view: MapViewPath,
  ) {}

  /**
   * How far the window reaches past now (T9): the forecast reach, while the
   * selection is live and the view has a forecast-bearing layer on. A past
   * window never reaches — there is nothing after its end to forecast into.
   */
  get reachMs(): number {
    if (!this.selection.range.live) return 0
    const forecasting = LAYERS.some((l) => l.forecast != null && layers.isOn(this.view, l.id))
    return forecasting ? layers.forecastReachMs : 0
  }

  /**
   * The window frame layers draw against, as epoch-ms: the selection, plus
   * the forecast reach on its right. Reactive (ticks while live).
   */
  get window(): Span {
    const range = this.selection.range
    return { from: range.from.getTime(), to: range.to.getTime() + this.reachMs }
  }

  /** The playhead's instant inside the window; parked, the selection's end (now, while live). */
  get instant(): number {
    return this.playhead.at(this.window, this.selection.range.to.getTime())
  }

  /** Live: the window follows now and the playhead rides its end. */
  get live(): boolean {
    return this.selection.range.live && this.playhead.parked
  }

  /** A layer's loaded frame list, or undefined before its first load. */
  framesOf(id: LayerId): readonly number[] | undefined {
    return this.frames[id]
  }

  /**
   * Record a layer's frame index (or forget it, on layer-off). An unchanged
   * list keeps its identity so a live window's refetch doesn't ripple.
   *
   * @param id The layer.
   * @param frames Its frame instants, ascending; null forgets them.
   * @param forecastFrom For a merged layer, the first forecast frame's
   *   instant (frames from there on come from the forecast archive).
   */
  setFrames(id: LayerId, frames: number[] | null, forecastFrom: number | null = null): void {
    this.failed[id] = false
    if (frames == null) {
      delete this.frames[id]
      delete this.forecastFrom[id]
      return
    }
    const prev = this.frames[id]
    const sameSplit = (this.forecastFrom[id] ?? null) === forecastFrom
    if (
      prev &&
      sameSplit &&
      prev.length === frames.length &&
      prev.at(-1) === frames.at(-1) &&
      prev[0] === frames[0]
    ) {
      return
    }
    if (forecastFrom == null) delete this.forecastFrom[id]
    else this.forecastFrom[id] = forecastFrom
    this.frames[id] = frames
  }

  /** Where a merged layer's forecast frames begin, or null with none loaded. */
  forecastStart(id: LayerId): number | null {
    return this.forecastFrom[id] ?? null
  }

  /** Whether a layer's frame is a forecast one. */
  isForecast(layer: LayerDef, frame: number): boolean {
    const start = this.forecastFrom[layer.id]
    return layer.forecast != null && start != null && frame >= start
  }

  /** The backend archive a layer's frame is drawn (and read) from. */
  archiveOfFrame(layer: LayerDef, frame: number): string {
    return this.isForecast(layer, frame) && layer.forecast
      ? layer.forecast
      : layers.archiveOf(layer.id)
  }

  /** Mark a layer's frame-index fetch as failed. */
  setFailed(id: LayerId): void {
    this.failed[id] = true
  }

  /** The frame layers a view has enabled, in registry order. */
  frameLayers(view: MapViewPath): LayerDef[] {
    return LAYERS.filter((l) => isFrameLayer(l) && layers.isOn(view, l.id))
  }

  /** The enabled frame layers with loaded frames, as clock inputs. */
  private clockLayers(view: MapViewPath): ClockLayer[] {
    return this.frameLayers(view).flatMap((l) => {
      const frames = this.frames[l.id]
      const clock = layerClock(l)
      return frames && clock ? [{ id: l.id, frames, ...clock }] : []
    })
  }

  /**
   * How long each of a layer's frames stays true. A row merged from two
   * archives answers per frame — an observed frame by the observed archive's
   * max age, a forecast frame by the forecast's — so a hole in what was
   * observed reads as a gap however sparse the forecast's far end is.
   * Undefined until the served registry has loaded.
   */
  private maxAgeOf(layer: LayerDef): MaxAge | undefined {
    const own = layerMeta.clockOf(layers.archiveOf(layer.id))
    if (!own) return undefined
    const ahead = layer.forecast ? layerMeta.clockOf(layer.forecast) : undefined
    if (!ahead) return own.maxAgeMs
    return mergedMaxAge(own.maxAgeMs, ahead.maxAgeMs, this.forecastStart(layer.id))
  }

  /** The frame a layer draws now (T1; live shows the newest regardless of age — T2). */
  frameFor(layer: LayerDef): number | null {
    const frames = this.frames[layer.id]
    const maxAge = this.maxAgeOf(layer)
    if (!frames || maxAge === undefined) return null
    return frameAt(frames, this.instant, maxAge, this.live)
  }

  /** What a layer is doing at the playhead — loading, failed, a frame, or a gap. */
  statusOf(layer: LayerDef): FrameStatus {
    const frames = this.frames[layer.id]
    const maxAge = this.maxAgeOf(layer)
    if (this.failed[layer.id] || (maxAge === undefined && layerMeta.failed)) {
      return { kind: 'failed' }
    }
    if (!frames || maxAge === undefined) return { kind: 'loading' }
    if (!frames.length) return { kind: 'empty' }
    const frame = this.frameFor(layer)
    if (frame != null) return { kind: 'shown', frame }
    return { kind: 'gap', gap: gapAt(frames, this.window, maxAge, this.instant) }
  }

  /** A layer's coverage holes across the window, for its scrubber lane. */
  gapsOf(layer: LayerDef): Span[] {
    const frames = this.frames[layer.id]
    const maxAge = this.maxAgeOf(layer)
    if (!frames || maxAge === undefined) return []
    return coverageGaps(frames, this.window, maxAge)
  }

  /** Step the playhead one lead-layer frame; a no-op at the window's edge. */
  step(view: MapViewPath, dir: -1 | 1): void {
    const next = stepTarget(this.clockLayers(view), this.instant, dir, this.window)
    this.playhead.playing = false
    if (next != null) this.playhead.seek(next)
  }

  /** The instant the next playback tick moves to (loops), or null with nothing to play. */
  nextInstant(view: MapViewPath): number | null {
    return nextPlayInstant(this.clockLayers(view), this.instant, this.window)
  }
}

/** The global axis: Map and Trends share its window. */
export const mainAxis = new TimeAxis(selection, '/map')

/** The Weather preset's own axis. */
export const weatherAxis = new TimeAxis(new SelectionStore(WEATHER_WINDOW_MS), '/weather')

/** The axis a map view draws against. */
export function axisFor(view: MapViewPath): TimeAxis {
  return view === '/weather' ? weatherAxis : mainAxis
}
