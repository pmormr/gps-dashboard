/**
 * Playhead-store unit tests — the instant against a window, parked vs scrubbed.
 */

import { describe, expect, it } from 'vitest'

import { PlayheadStore, SPEEDS } from './playhead.svelte'

const WINDOW = { from: 1_000, to: 5_000 }

describe('at', () => {
  it('rides the window end while parked — including when the window moves', () => {
    const playhead = new PlayheadStore()
    expect(playhead.parked).toBe(true)
    expect(playhead.at(WINDOW)).toBe(5_000)
    expect(playhead.at({ from: 2_000, to: 6_000 })).toBe(6_000)
  })

  it('parks at now when the window reaches past it', () => {
    const playhead = new PlayheadStore()
    expect(playhead.at({ from: 1_000, to: 9_000 }, 5_000)).toBe(5_000)
    playhead.seek(8_000)
    expect(playhead.at({ from: 1_000, to: 9_000 }, 5_000)).toBe(8_000)
  })

  it('holds a scrubbed instant', () => {
    const playhead = new PlayheadStore()
    playhead.seek(3_000)
    expect(playhead.parked).toBe(false)
    expect(playhead.at(WINDOW)).toBe(3_000)
  })

  it('clamps a scrubbed instant into a window that moved away', () => {
    const playhead = new PlayheadStore()
    playhead.seek(3_000)
    expect(playhead.at({ from: 4_000, to: 8_000 })).toBe(4_000)
    expect(playhead.at({ from: 0, to: 2_000 })).toBe(2_000)
  })
})

describe('park', () => {
  it('returns to the window end and stops playback', () => {
    const playhead = new PlayheadStore()
    playhead.seek(3_000)
    playhead.playing = true
    playhead.park()
    expect(playhead.parked).toBe(true)
    expect(playhead.playing).toBe(false)
    expect(playhead.at(WINDOW)).toBe(5_000)
  })
})

describe('speed', () => {
  it('cycles through the speeds and wraps', () => {
    const playhead = new PlayheadStore()
    const start = playhead.speed
    for (let i = 0; i < SPEEDS.length; i++) playhead.cycleSpeed()
    expect(playhead.speed).toBe(start)
    playhead.cycleSpeed()
    expect(playhead.speed).not.toBe(start)
  })
})
