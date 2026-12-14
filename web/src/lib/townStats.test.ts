import { describe, expect, it } from 'vitest'
import type { PlaceStatsResponse } from './api'
import { fmtDollars, fmtRatio, statCells } from './townStats'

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

  it('treats a township figure as the town\'s own', () => {
    const base = response()
    const township = response({
      stats: { income: { ...base.stats.income, kind: 'cousub', name: 'Edison' } },
    })
    expect(statCells(township, 7).map((c) => [c.text, c.wide])).toEqual([['$97k', false]])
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

describe('fmtRatio', () => {
  it('keeps one decimal under 10 and none above', () => {
    expect(fmtRatio(0.42)).toBe('0.4×')
    expect(fmtRatio(1.8)).toBe('1.8×')
    expect(fmtRatio(9.96)).toBe('10×')
    expect(fmtRatio(12.4)).toBe('12×')
    expect(fmtRatio(-1)).toBe('0.0×')
  })
})

describe('crime cells', () => {
  const us = {
    region_id: 'us',
    kind: 'us',
    name: 'United States',
    stats: {
      violent_crime: { value: 360, source: 'fbi', period: '2023-2025' },
      property_crime: { value: 1750, source: 'fbi', period: '2023-2025' },
    },
  }
  const crime = {
    violent_crime: {
      value: 320,
      source: 'fbi',
      period: '2023-2025',
      region_id: 'place:5613900',
      kind: 'place',
      name: 'Cheyenne',
    },
    property_crime: {
      value: 3150,
      source: 'fbi',
      period: '2023-2025',
      region_id: 'county:56021',
      kind: 'county',
      name: 'Laramie County',
    },
  }

  it('show a multiple of the national rate on the second line', () => {
    const cells = statCells(response({ stats: crime, layers: [us] }), 7)
    expect(cells.map((c) => [c.label, c.text, c.line, c.wide])).toEqual([
      ['VIOL', '0.9×', 2, false],
      ['PROP', '~1.8×', 2, true],
    ])
    expect(cells[0].title).toBe('Cheyenne · FBI 2023-2025 · 320 per 100k a year vs 360 US')
  })

  it('are skipped without a national rate to compare against', () => {
    expect(statCells(response({ stats: crime, layers: [] }), 7)).toEqual([])
  })

  it('leave the money cells on the first line', () => {
    const all = response({ stats: { ...response().stats, ...crime }, layers: [us] })
    expect(statCells(all, 7).map((c) => c.line)).toEqual([1, 1, 2, 2])
  })
})
