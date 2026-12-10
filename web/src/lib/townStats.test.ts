import { describe, expect, it } from 'vitest'
import type { PlaceStatsResponse } from './api'
import { fmtDollars, statCells } from './townStats'

function response(over: Partial<PlaceStatsResponse> = {}): PlaceStatsResponse {
  return {
    place_id: 7,
    stats: {
      home_value: {
        value: 497932,
        source: 'zillow',
        period: '2026-10',
        region_id: 'place:0844320',
        kind: 'place',
        name: 'Leadville',
      },
      income: {
        value: 96575,
        source: 'acs',
        period: '2020-2024',
        region_id: 'county:08065',
        kind: 'county',
        name: 'Lake County',
      },
    },
    layers: [],
    synced_at: '2026-12-10T00:00:00.000Z',
    ...over,
  }
}

describe('fmtDollars', () => {
  it('compacts by magnitude', () => {
    expect(fmtDollars(950)).toBe('$950')
    expect(fmtDollars(86350)).toBe('$86k')
    expect(fmtDollars(497932)).toBe('$498k')
    expect(fmtDollars(1_394_500)).toBe('$1.4M')
  })

  it('rolls 999.5k+ into millions rather than "$1000k"', () => {
    expect(fmtDollars(999_400)).toBe('$999k')
    expect(fmtDollars(999_600)).toBe('$1.0M')
  })

  it('never shows a negative', () => {
    expect(fmtDollars(-5)).toBe('$0')
  })
})

describe('statCells', () => {
  it('orders income before home value and marks a wider-region figure', () => {
    const cells = statCells(response(), 7)
    expect(cells.map((c) => [c.label, c.text, c.wide])).toEqual([
      ['INC', '~$97k', true],
      ['HOME', '$498k', false],
    ])
    expect(cells[0].title).toBe('Lake County · ACS 2020-2024')
  })

  it('skips a metric the response lacks', () => {
    const only = response({ stats: { home_value: response().stats.home_value } })
    expect(statCells(only, 7).map((c) => c.metric)).toEqual(['home_value'])
  })

  it('is empty for no response or a late answer for another town', () => {
    expect(statCells(null, 7)).toEqual([])
    expect(statCells(response(), 8)).toEqual([])
  })
})
