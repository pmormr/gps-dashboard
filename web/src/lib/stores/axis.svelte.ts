/**
 * Time axes — a selection window, the playhead inside it, and the frame
 * lists of the frame layers drawn against it.
 *
 * A window is per view (plans/data-layers-plan.md T8): Map and Trends share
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
  nextPlayInstant,
  type Span,
  stepInstant,
  leadLayer,
} from '../frameClock'
import {
  isFrameLayer,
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

  /** @param selection The window this axis's playhead lives in. */
  constructor(readonly selection: SelectionStore) {}

  /** The selection window as epoch-ms. Reactive (ticks while live). */
  get window(): Span {
    const range = this.selection.range
    return { from: range.from.getTime(), to: range.to.getTime() }
  }

  /** The playhead's instant inside the window. */
  get instant(): number {
    return this.playhead.at(this.window)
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
   */
  setFrames(id: LayerId, frames: number[] | null): void {
    this.failed[id] = false
    if (frames == null) {
      delete this.frames[id]
      return
    }
    const prev = this.frames[id]
    if (prev && prev.length === frames.length && prev.at(-1) === frames.at(-1) && prev[0] === frames[0]) {
      return
    }
    this.frames[id] = frames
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
      const clock = layerMeta.clockOf(layers.archiveOf(l.id))
      return frames && clock ? [{ id: l.id, frames, ...clock }] : []
    })
  }

  /** The frame a layer draws now (T1; live shows the newest regardless of age — T2). */
  frameFor(layer: LayerDef): number | null {
    const frames = this.frames[layer.id]
    const clock = layerMeta.clockOf(layers.archiveOf(layer.id))
    if (!frames || !clock) return null
    return frameAt(frames, this.instant, clock.maxAgeMs, this.live)
  }

  /** What a layer is doing at the playhead — loading, failed, a frame, or a gap. */
  statusOf(layer: LayerDef): FrameStatus {
    const frames = this.frames[layer.id]
    const clock = layerMeta.clockOf(layers.archiveOf(layer.id))
    if (this.failed[layer.id] || (!clock && layerMeta.failed)) return { kind: 'failed' }
    if (!frames || !clock) return { kind: 'loading' }
    if (!frames.length) return { kind: 'empty' }
    const frame = this.frameFor(layer)
    if (frame != null) return { kind: 'shown', frame }
    return { kind: 'gap', gap: gapAt(frames, this.window, clock.maxAgeMs, this.instant) }
  }

  /** A layer's coverage holes across the window, for its scrubber lane. */
  gapsOf(layer: LayerDef): Span[] {
    const frames = this.frames[layer.id]
    const clock = layerMeta.clockOf(layers.archiveOf(layer.id))
    if (!frames || !clock) return []
    return coverageGaps(frames, this.window, clock.maxAgeMs)
  }

  /** Step the playhead one lead-layer frame; a no-op at the window's edge. */
  step(view: MapViewPath, dir: -1 | 1): void {
    const lead = leadLayer(this.clockLayers(view), this.window)
    const next = lead ? stepInstant(lead.frames, this.instant, dir, this.window) : null
    this.playhead.playing = false
    if (next != null) this.playhead.seek(next)
  }

  /** The instant the next playback tick moves to (loops), or null with nothing to play. */
  nextInstant(view: MapViewPath): number | null {
    return nextPlayInstant(this.clockLayers(view), this.instant, this.window)
  }
}

/** The global axis: Map and Trends share its window. */
export const mainAxis = new TimeAxis(selection)

/** The Weather preset's own axis. */
export const weatherAxis = new TimeAxis(new SelectionStore(WEATHER_WINDOW_MS))

/** The axis a map view draws against. */
export function axisFor(view: MapViewPath): TimeAxis {
  return view === '/weather' ? weatherAxis : mainAxis
}
