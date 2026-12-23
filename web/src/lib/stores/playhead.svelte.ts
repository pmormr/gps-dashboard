/**
 * The playhead — an instant inside a selection window.
 *
 * The window is a *range* (range layers draw everything inside it); the
 * playhead is the one instant frame layers answer for. Parked, it sits at the
 * window's end — which is "now" while the window is live — and Play animates
 * it across the window. One playhead belongs to one window: the store holds
 * no window of its own and reads the instant against whichever window it is
 * asked about, so a zoom or shift of the window re-clamps it for free.
 */

import type { Span } from '../frameClock'

/** A playback speed: the *minimum* dwell per frame (a slow link holds longer). */
export interface Speed {
  label: string
  dwellMs: number
}

/** Playback speeds, slowest first. */
export const SPEEDS: readonly Speed[] = [
  { label: '1×', dwellMs: 600 },
  { label: '2×', dwellMs: 300 },
  { label: '4×', dwellMs: 150 },
]

export class PlayheadStore {
  /** The scrubbed instant (epoch-ms); null = parked at the window's end. */
  private instant = $state<number | null>(null)
  playing = $state(false)
  private speedIdx = $state(1)

  /** Whether the playhead rides the window's end rather than a scrubbed instant. */
  get parked(): boolean {
    return this.instant == null
  }

  /** The current playback speed. */
  get speed(): Speed {
    return SPEEDS[this.speedIdx]
  }

  /**
   * The playhead's instant for a window: the window's end while parked, else
   * the scrubbed instant clamped into the window.
   *
   * @param window The selection window the playhead lives in.
   * @returns The instant frame layers resolve against.
   */
  at(window: Span): number {
    if (this.instant == null) return window.to
    return Math.min(window.to, Math.max(window.from, this.instant))
  }

  /** Move to an instant (scrub, step, or a playback tick). */
  seek(t: number): void {
    this.instant = t
  }

  /** Return to the window's end and stop playing. */
  park(): void {
    this.instant = null
    this.playing = false
  }

  /** Advance to the next playback speed, wrapping. */
  cycleSpeed(): void {
    this.speedIdx = (this.speedIdx + 1) % SPEEDS.length
  }
}
