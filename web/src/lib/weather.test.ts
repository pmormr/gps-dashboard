import { describe, expect, it } from 'vitest'

import type { Feature } from 'geojson'

import {
  alertSetKey,
  alertsAt,
  formatBytes,
  frameAgeLabel,
  needsRecenter,
  scaleRamp,
  sliceRange,
  valuePopupHtml,
} from './weather'

/** A history feature active over `[start, end)`. */
function alert(id: string, start: number, end: number): Feature {
  return { type: 'Feature', geometry: null as never, properties: { id, start_ms: start, end_ms: end } }
}

describe('alertsAt', () => {
  const history = [alert('a', 100, 200), alert('b', 150, 400), alert('c', 400, 500)]

  it('keeps the alerts whose interval holds the instant', () => {
    expect(alertsAt(history, 160).map((f) => f.properties?.id)).toEqual(['a', 'b'])
  })

  it('treats the interval as closed at the start and open at the end', () => {
    expect(alertsAt(history, 100).map((f) => f.properties?.id)).toEqual(['a'])
    expect(alertsAt(history, 200).map((f) => f.properties?.id)).toEqual(['b'])
    expect(alertsAt(history, 400).map((f) => f.properties?.id)).toEqual(['c'])
  })

  it('is empty outside every interval', () => {
    expect(alertsAt(history, 50)).toEqual([])
    expect(alertsAt(history, 500)).toEqual([])
  })
})

describe('alertSetKey', () => {
  it('ignores order and tells different sets apart', () => {
    const a = alert('a', 0, 1)
    const b = alert('b', 0, 1)
    expect(alertSetKey([a, b])).toBe(alertSetKey([b, a]))
    expect(alertSetKey([a])).not.toBe(alertSetKey([a, b]))
    expect(alertSetKey([])).toBe('')
  })
})

describe('sliceRange', () => {
  it('covers everything when the list fits the cap', () => {
    expect(sliceRange(30, 29, 48)).toEqual({ start: 0, end: 30 })
    expect(sliceRange(0, 0, 48)).toEqual({ start: 0, end: 0 })
  })

  it('centers the cap on the index', () => {
    expect(sliceRange(2900, 1000, 48)).toEqual({ start: 976, end: 1024 })
  })

  it('clamps at both ends', () => {
    expect(sliceRange(2900, 3, 48)).toEqual({ start: 0, end: 48 })
    expect(sliceRange(2900, 2899, 48)).toEqual({ start: 2852, end: 2900 })
  })
})

describe('needsRecenter', () => {
  const range = { start: 100, end: 148 }

  it('is false comfortably inside the range', () => {
    expect(needsRecenter(range, 2900, 124, 8)).toBe(false)
  })

  it('is true outside the range', () => {
    expect(needsRecenter(range, 2900, 99, 8)).toBe(true)
    expect(needsRecenter(range, 2900, 148, 8)).toBe(true)
  })

  it('is true within the margin of an edge with frames beyond it', () => {
    expect(needsRecenter(range, 2900, 105, 8)).toBe(true)
    expect(needsRecenter(range, 2900, 141, 8)).toBe(true)
  })

  it('ignores edges the list actually ends at', () => {
    expect(needsRecenter({ start: 0, end: 48 }, 2900, 3, 8)).toBe(false)
    expect(needsRecenter({ start: 2852, end: 2900 }, 2900, 2897, 8)).toBe(false)
    // The whole list loaded: never recenters.
    expect(needsRecenter({ start: 0, end: 30 }, 30, 0, 8)).toBe(false)
    expect(needsRecenter({ start: 0, end: 30 }, 30, 29, 8)).toBe(false)
  })
})

describe('formatBytes', () => {
  it('renders bytes below 1 kB', () => {
    expect(formatBytes(0)).toBe('0 B')
    expect(formatBytes(1023)).toBe('1023 B')
  })

  it('renders kB below 1 MB', () => {
    expect(formatBytes(1024)).toBe('1 kB')
    expect(formatBytes(22_000)).toBe('21 kB')
    expect(formatBytes(1_048_575)).toBe('1024 kB')
  })

  it('renders MB with one decimal below 10 MB, whole above', () => {
    expect(formatBytes(1_048_576)).toBe('1.0 MB')
    expect(formatBytes(2_700_000)).toBe('2.6 MB')
    expect(formatBytes(10_485_760)).toBe('10 MB')
    expect(formatBytes(52_428_800)).toBe('50 MB')
  })
})

describe('frameAgeLabel', () => {
  const now = 1_788_270_000_000

  it('reads "now" under a minute', () => {
    expect(frameAgeLabel(now - 30_000, now)).toBe('now')
  })

  it('reads minutes under an hour', () => {
    expect(frameAgeLabel(now - 9 * 60_000, now)).toBe('9 min ago')
  })

  it('reads hours + minutes past an hour', () => {
    expect(frameAgeLabel(now - 90 * 60_000, now)).toBe('1h 30m ago')
    expect(frameAgeLabel(now - 120 * 60_000, now)).toBe('2h ago')
  })
})

describe('scaleRamp', () => {
  it('runs between the stops just inside the clamp ends', () => {
    const ramp = scaleRamp({
      unit: '°F',
      offset: 61,
      stops: [
        [-60, '#000000'],
        [-20, '#111111'],
        [45, '#222222'],
        [110, '#333333'],
        [194, '#444444'],
      ],
    })
    expect(ramp.low).toBe(-20)
    expect(ramp.high).toBe(110)
    expect(ramp.gradient).toBe(
      'linear-gradient(to right, #111111 0.0%, #222222 50.0%, #333333 100.0%)',
    )
  })

  it('uses every stop of a short scale', () => {
    const ramp = scaleRamp({ unit: 'in', offset: 1, stops: [[0, '#000000'], [10, '#ffffff']] })
    expect([ramp.low, ramp.high]).toEqual([0, 10])
  })
})

describe('valuePopupHtml', () => {
  it('shows the reading with its unit, or says there is none', () => {
    const html = valuePopupHtml([
      { label: 'Temperature', frame: 0, value: 37, unit: '°F' },
      { label: 'Other <b>', frame: 0, value: null, unit: 'x' },
    ])
    expect(html).toContain('>37 °F<')
    expect(html).toContain('No data here')
    expect(html).toContain('Temperature · ')
    expect(html).toContain('Other &lt;b&gt;')
  })
})
