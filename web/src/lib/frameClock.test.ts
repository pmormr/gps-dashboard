/**
 * Frame-clock unit tests — the T1/T2/T4 rules as tables.
 */

import { describe, expect, it } from 'vitest'

import {
  type ClockLayer,
  coverageGaps,
  firstInWindow,
  frameAt,
  gapAt,
  leadLayer,
  nearestIndex,
  newestFrame,
  nextPlayInstant,
  resolveFrame,
  stepInstant,
} from './frameClock'

const MIN = 60_000
const FRAMES = [0, 7 * MIN, 14 * MIN, 60 * MIN, 67 * MIN]
const MAX_AGE = 15 * MIN

describe('resolveFrame', () => {
  it('returns the newest frame at or before t', () => {
    expect(resolveFrame(FRAMES, 7 * MIN, MAX_AGE)).toBe(7 * MIN)
    expect(resolveFrame(FRAMES, 13 * MIN, MAX_AGE)).toBe(7 * MIN)
    expect(resolveFrame(FRAMES, 14 * MIN, MAX_AGE)).toBe(14 * MIN)
  })

  it('holds a frame through its max age, then resolves to nothing', () => {
    expect(resolveFrame(FRAMES, 29 * MIN, MAX_AGE)).toBe(14 * MIN)
    expect(resolveFrame(FRAMES, 29 * MIN + 1, MAX_AGE)).toBeNull()
    expect(resolveFrame(FRAMES, 59 * MIN, MAX_AGE)).toBeNull()
  })

  it('resolves to nothing before the first frame, in the future, and when empty', () => {
    expect(resolveFrame(FRAMES, -1, MAX_AGE)).toBeNull()
    expect(resolveFrame(FRAMES, 200 * MIN, MAX_AGE)).toBeNull()
    expect(resolveFrame([], 0, MAX_AGE)).toBeNull()
  })
})

describe('newestFrame', () => {
  it('ignores age — the live-mode exception', () => {
    expect(newestFrame(FRAMES)).toBe(67 * MIN)
    expect(newestFrame([])).toBeNull()
  })
})

describe('leadLayer', () => {
  const radar: ClockLayer = { id: 'radar', frames: FRAMES, cadenceMs: 7 * MIN, maxAgeMs: MAX_AGE }
  const temp: ClockLayer = {
    id: 'temp',
    frames: [0, 60 * MIN],
    cadenceMs: 60 * MIN,
    maxAgeMs: 90 * MIN,
  }

  it('picks the finest cadence', () => {
    expect(leadLayer([temp, radar], { from: 0, to: 70 * MIN })?.id).toBe('radar')
  })

  it('skips a layer with no frame in the window', () => {
    const lateRadar = { ...radar, frames: [500 * MIN] }
    expect(leadLayer([temp, lateRadar], { from: 0, to: 70 * MIN })?.id).toBe('temp')
    expect(leadLayer([lateRadar], { from: 0, to: 70 * MIN })).toBeNull()
  })
})

describe('stepInstant', () => {
  const window = { from: 0, to: 70 * MIN }

  it('steps to the neighbouring frame', () => {
    expect(stepInstant(FRAMES, 7 * MIN, 1, window)).toBe(14 * MIN)
    expect(stepInstant(FRAMES, 7 * MIN, -1, window)).toBe(0)
  })

  it('steps back onto the frame under a between-frames playhead', () => {
    expect(stepInstant(FRAMES, 10 * MIN, -1, window)).toBe(7 * MIN)
    expect(stepInstant(FRAMES, 10 * MIN, 1, window)).toBe(14 * MIN)
  })

  it('steps across a gap to the next captured frame', () => {
    expect(stepInstant(FRAMES, 14 * MIN, 1, window)).toBe(60 * MIN)
  })

  it('stops at the window edges', () => {
    expect(stepInstant(FRAMES, 67 * MIN, 1, window)).toBeNull()
    expect(stepInstant(FRAMES, 0, -1, window)).toBeNull()
    expect(stepInstant(FRAMES, 14 * MIN, 1, { from: 0, to: 30 * MIN })).toBeNull()
  })
})

describe('firstInWindow', () => {
  it('finds where a loop restarts', () => {
    expect(firstInWindow(FRAMES, { from: 0, to: 70 * MIN })).toBe(0)
    expect(firstInWindow(FRAMES, { from: 8 * MIN, to: 70 * MIN })).toBe(14 * MIN)
    expect(firstInWindow(FRAMES, { from: 20 * MIN, to: 50 * MIN })).toBeNull()
  })
})

describe('coverageGaps', () => {
  it('reports the hole between captures and the tail past the last frame', () => {
    expect(coverageGaps(FRAMES, { from: 0, to: 100 * MIN }, MAX_AGE)).toEqual([
      { from: 29 * MIN, to: 60 * MIN },
      { from: 82 * MIN, to: 100 * MIN },
    ])
  })

  it('reports nothing for a covered window', () => {
    expect(coverageGaps(FRAMES, { from: 0, to: 29 * MIN }, MAX_AGE)).toEqual([])
  })

  it('counts a frame from before the window as covering its left edge', () => {
    expect(coverageGaps(FRAMES, { from: 20 * MIN, to: 40 * MIN }, MAX_AGE)).toEqual([
      { from: 29 * MIN, to: 40 * MIN },
    ])
  })

  it('reports the lead-in before the first frame and a wholly empty window', () => {
    expect(coverageGaps(FRAMES, { from: 40 * MIN, to: 65 * MIN }, MAX_AGE)).toEqual([
      { from: 40 * MIN, to: 60 * MIN },
    ])
    expect(coverageGaps([], { from: 0, to: 10 * MIN }, MAX_AGE)).toEqual([{ from: 0, to: 10 * MIN }])
  })
})

describe('frameAt', () => {
  it('is strict off-live and newest-regardless while live', () => {
    expect(frameAt(FRAMES, 50 * MIN, MAX_AGE, false)).toBeNull()
    expect(frameAt(FRAMES, 500 * MIN, MAX_AGE, true)).toBe(67 * MIN)
  })
})

describe('nearestIndex', () => {
  it('centers on the closest frame, also inside a gap', () => {
    expect(nearestIndex(FRAMES, 8 * MIN)).toBe(1)
    expect(nearestIndex(FRAMES, 30 * MIN)).toBe(2)
    expect(nearestIndex(FRAMES, 50 * MIN)).toBe(3)
    expect(nearestIndex(FRAMES, -5 * MIN)).toBe(0)
    expect(nearestIndex(FRAMES, 999 * MIN)).toBe(4)
  })
})

describe('nextPlayInstant', () => {
  const radar: ClockLayer = { id: 'radar', frames: FRAMES, cadenceMs: 7 * MIN, maxAgeMs: MAX_AGE }
  const window = { from: 0, to: 70 * MIN }

  it('advances one lead frame', () => {
    expect(nextPlayInstant([radar], 7 * MIN, window)).toBe(14 * MIN)
  })

  it('wraps to the window start from the last frame — and from a parked playhead', () => {
    expect(nextPlayInstant([radar], 67 * MIN, window)).toBe(0)
    expect(nextPlayInstant([radar], 70 * MIN, window)).toBe(0)
  })

  it('has nothing to play without frames in the window', () => {
    expect(nextPlayInstant([radar], 0, { from: 200 * MIN, to: 300 * MIN })).toBeNull()
    expect(nextPlayInstant([], 0, window)).toBeNull()
  })
})

describe('gapAt', () => {
  const window = { from: 0, to: 100 * MIN }

  it('names the hole the playhead sits in', () => {
    expect(gapAt(FRAMES, window, MAX_AGE, 40 * MIN)).toEqual({ from: 29 * MIN, to: 60 * MIN })
  })

  it('is null where a frame covers the playhead', () => {
    expect(gapAt(FRAMES, window, MAX_AGE, 10 * MIN)).toBeNull()
  })
})
