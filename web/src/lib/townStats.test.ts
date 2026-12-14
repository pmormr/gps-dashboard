import { describe, expect, it } from 'vitest'
import type { PlaceStatsResponse } from './api'
import {
  collegeFlag,
  crimeTrends,
  fmtDollars,
  fmtRatio,
  layerRows,
  statCells,
  trendGeometry,
} from './townStats'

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
    history: {},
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

  it('are skipped when only the national figure exists', () => {
    const national = { violent_crime: { ...crime.violent_crime, kind: 'us', name: 'United States' } }
    expect(statCells(response({ stats: national, layers: [us] }), 7)).toEqual([])
  })

  it('are skipped without a national rate to compare against', () => {
    expect(statCells(response({ stats: crime, layers: [] }), 7)).toEqual([])
  })

  it('leave the money cells on the first line', () => {
    const all = response({ stats: { ...response().stats, ...crime }, layers: [us] })
    expect(statCells(all, 7).map((c) => c.line)).toEqual([1, 1, 2, 2])
  })
})

describe('lodging cell', () => {
  const lodging = (kind: string, name: string, value: number) => ({
    value,
    source: 'gsa',
    period: 'FY2027',
    region_id: 'x',
    kind,
    name,
  })
  const stats = {
    lodging_m01: lodging('county', 'Pitkin County', 419),
    lodging_m07: lodging('county', 'Pitkin County', 217),
  }

  it("shows this month's per diem, unmarked at county level", () => {
    const january = statCells(response({ stats }), 7, new Date(2027, 0, 15))
    expect(january.map((c) => [c.label, c.text, c.line, c.wide])).toEqual([
      ['STAY', '$419', 2, false],
    ])
    expect(statCells(response({ stats }), 7, new Date(2027, 6, 4))[0].text).toBe('$217')
    expect(statCells(response({ stats }), 7, new Date(2027, 3, 1))).toEqual([])
  })

  it('marks the national standard rate as a wider figure', () => {
    const standard = { lodging_m01: lodging('us', 'United States', 113) }
    expect(statCells(response({ stats: standard }), 7, new Date(2027, 0, 15))[0].text).toBe('~$113')
  })
})

describe('collegeFlag', () => {
  const students = (value: number, kind = 'place') =>
    response({
      stats: {
        students: { value, source: 'scorecard', period: 'latest', region_id: 'x', kind, name: 'X' },
      },
    })

  it('flags a town whose students are a fifth of its residents', () => {
    const flag = collegeFlag(students(48104), 7, 106803)
    expect(flag?.title).toBe('College town · 48,104 students (45% of residents)')
  })

  it('ignores a small share, a handful of students, or a wider region', () => {
    expect(collegeFlag(students(48104), 7, 1_600_000)).toBeNull()
    expect(collegeFlag(students(400), 7, 900)).toBeNull()
    expect(collegeFlag(students(48104, 'county'), 7, 106803)).toBeNull()
    expect(collegeFlag(students(48104), 8, 106803)).toBeNull()
    expect(collegeFlag(students(48104), 7, null)).toBeNull()
  })
})

function stat(value: number, source = 'fbi', period = '2023-2025') {
  return { value, source, period }
}

function layered(): PlaceStatsResponse {
  return response({
    layers: [
      {
        region_id: 'place:0844320',
        kind: 'place',
        name: 'Leadville',
        stats: { home_value: stat(497932, 'zillow'), violent_crime: stat(180) },
      },
      {
        region_id: 'county:08065',
        kind: 'county',
        name: 'Lake County',
        stats: {
          income: stat(96575, 'acs'),
          violent_crime: stat(540),
          lodging_m01: stat(110, 'gsa'),
          lodging_m07: stat(165, 'gsa'),
        },
      },
      {
        region_id: 'us',
        kind: 'us',
        name: 'United States',
        stats: { income: stat(78538, 'acs'), violent_crime: stat(360), property_crime: stat(1917) },
      },
    ],
  })
}

describe('layerRows', () => {
  it('lists each layer with only the figures set at that layer', () => {
    const rows = layerRows(layered(), 7, new Date(2026, 6, 4))
    expect(rows.map((row) => [row.tag, row.name])).toEqual([
      ['TOWN', 'Leadville'],
      ['CO', 'Lake County'],
      ['US', 'United States'],
    ])
    expect(rows[0].cells).toEqual([null, '$498k', '0.5×', null, null])
    expect(rows[1].cells).toEqual(['$97k', null, '1.5×', null, '$165'])
  })

  it('shows the national rate itself in the US row', () => {
    const rows = layerRows(layered(), 7, new Date(2026, 0, 4))
    expect(rows[2].cells).toEqual(['$79k', null, '360', '1,917', null])
    expect(rows[1].cells[4]).toBe('$110')
  })

  it('is empty for another place or no response', () => {
    expect(layerRows(layered(), 8)).toEqual([])
    expect(layerRows(null, 7)).toEqual([])
  })
})

describe('crimeTrends', () => {
  const history = {
    violent_crime: {
      region_id: 'place:0844320',
      points: [
        ['2000', 300],
        ['2001', 600],
        ['2003', 900],
        ['2004', 300],
      ] as [string, number][],
      us: ['2000', '2001', '2002', '2003', '2004'].map((y): [string, number] => [y, 300]),
    },
  }

  it('averages the trailing three years that have a figure, over the national rate', () => {
    const [trend] = crimeTrends({ ...layered(), history }, 7)
    expect(trend).toMatchObject({
      metric: 'violent_crime',
      label: 'VIOLENT',
      region: 'Leadville',
      firstYear: 2000,
      lastYear: 2004,
    })
    expect(trend.ratios).toEqual([1, 1.5, null, 2.5, 2])
    expect(trend.latest).toBe(2)
  })

  it('skips a metric with under two usable years and a year the nation lacks', () => {
    const thin = {
      violent_crime: { ...history.violent_crime, us: [['2000', 300]] as [string, number][] },
    }
    expect(crimeTrends({ ...layered(), history: thin }, 7)).toEqual([])
    expect(crimeTrends({ ...layered(), history }, 8)).toEqual([])
  })
})

describe('trendGeometry', () => {
  it('keeps the national rate on the scale when every point is under it', () => {
    const geometry = trendGeometry([0.2, null, 0.4], 100, 40, 0)
    expect(geometry?.baseline).toBe(0)
    expect(geometry?.path).toBe('M0.0 40.0 L100.0 30.0')
    expect(geometry?.end).toEqual({ x: 100, y: 30 })
  })

  it('keeps the national rate on the scale when every point is over it', () => {
    expect(trendGeometry([3, 2], 100, 40, 0)?.baseline).toBe(40)
  })

  it('is null without two points', () => {
    expect(trendGeometry([null, 1.2], 100, 40)).toBeNull()
  })
})
