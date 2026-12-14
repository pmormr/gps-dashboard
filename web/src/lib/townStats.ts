/**
 * The Drive HUD's area-statistics readout: compact formatting and the ordered
 * cells shown beside the current town's population. Pure — the view owns the
 * fetch (`getPlaceStats`).
 */

import type { HeadlineStat, PlaceStatsResponse } from './api'

/** One readout cell: a short label and a compact value. */
export interface StatCell {
  metric: string
  label: string
  text: string
  /** Readout line: 1 = money (beside the population), 2 = crime. */
  line: 1 | 2
  /** The figure belongs to a wider region than the town (its county, state…). */
  wide: boolean
  /** Hover/long-press text naming the region, source and period. */
  title: string
}

interface CellSpec {
  metric: string
  label: string
  line: 1 | 2
  /** `dollars` shows the value; `ratio` shows it as a multiple of the US row. */
  as: 'dollars' | 'ratio'
  /** The metric is stored per calendar month (`<metric>_mNN`); show this month's. */
  monthly?: boolean
  /** Region kinds the figure is natively set at — anything wider is marked. */
  native?: ReadonlySet<string>
}

/** Readout order and labels; a metric the response lacks is skipped. */
const CELLS: readonly CellSpec[] = [
  { metric: 'income', label: 'INC', line: 1, as: 'dollars' },
  { metric: 'home_value', label: 'HOME', line: 1, as: 'dollars' },
  { metric: 'violent_crime', label: 'VIOL', line: 2, as: 'ratio' },
  { metric: 'property_crime', label: 'PROP', line: 2, as: 'ratio' },
  {
    metric: 'lodging',
    label: 'STAY',
    line: 2,
    as: 'dollars',
    monthly: true,
    native: new Set(['place', 'cousub', 'county']),
  },
]

/** A town counts as a college town from this share of students to residents… */
export const COLLEGE_MIN_SHARE = 0.2
/** …and this many students (a seminary of 300 in a village of 900 is not one). */
export const COLLEGE_MIN_STUDENTS = 1000

/** Region kinds that are the town itself — a Census place, or a township / New England town. */
const TOWN_KINDS: ReadonlySet<string> = new Set(['place', 'cousub'])

/** Compact dollars: $950 · $86k · $498k · $1.4M. */
export function fmtDollars(n: number): string {
  const v = Math.max(0, n)
  if (v < 1000) return `$${Math.round(v)}`
  if (v < 999_500) return `$${Math.round(v / 1000)}k`
  return `$${(v / 1_000_000).toFixed(1)}M`
}

/** A multiple of the national figure: 0.4× · 1.8× · 12×. */
export function fmtRatio(r: number): string {
  const v = Math.max(0, r)
  return v < 9.95 ? `${v.toFixed(1)}×` : `${Math.round(v)}×`
}

/** The national value for a metric — the `us` layer's — or null. */
function usValue(stats: PlaceStatsResponse, metric: string): number | null {
  const us = stats.layers.find((layer) => layer.kind === 'us')
  const value = us?.stats[metric]?.value
  return value != null && value > 0 ? value : null
}

function cell(spec: CellSpec, stat: HeadlineStat, stats: PlaceStatsResponse): StatCell | null {
  const wide = !(spec.native ?? TOWN_KINDS).has(stat.kind)
  const where = `${stat.name} · ${stat.source.toUpperCase()} ${stat.period}`
  let text: string
  let title = where
  if (spec.as === 'ratio') {
    const us = usValue(stats, spec.metric)
    // Resolved at the nation itself there is nothing local to compare: 1.0× says nothing.
    if (us == null || stat.kind === 'us') return null
    text = fmtRatio(stat.value / us)
    title = `${where} · ${Math.round(stat.value)} per 100k a year vs ${Math.round(us)} US`
  } else {
    text = fmtDollars(stat.value)
  }
  return {
    metric: spec.metric,
    label: spec.label,
    text: `${wide ? '~' : ''}${text}`,
    line: spec.line,
    wide,
    title,
  }
}

/**
 * The cells to show for a stats response, in readout order. Empty when the
 * response is missing or answers for a different place than `placeId` (a
 * fetch for the previous town that landed late). A crime cell needs the
 * national rate to compare against and is skipped without it; the lodging
 * cell shows the per diem for `now`'s calendar month.
 */
export function statCells(
  stats: PlaceStatsResponse | null,
  placeId: number,
  now: Date = new Date(),
): StatCell[] {
  if (!stats || stats.place_id !== placeId) return []
  const month = String(now.getMonth() + 1).padStart(2, '0')
  return CELLS.flatMap((spec) => {
    const stat = stats.stats[spec.monthly ? `${spec.metric}_m${month}` : spec.metric]
    const built = stat ? cell(spec, stat, stats) : null
    return built ? [built] : []
  })
}

/** The college-town flag: student count and its share of the town's residents. */
export interface CollegeFlag {
  students: number
  share: number
  title: string
}

/**
 * Whether the town is a college town: the students enrolled *in this town*
 * (never a wider region's) against its residents. Null when it is not one,
 * or when the response answers for another place.
 */
export function collegeFlag(
  stats: PlaceStatsResponse | null,
  placeId: number,
  population: number | null,
): CollegeFlag | null {
  const stat = stats?.place_id === placeId ? stats.stats.students : undefined
  if (!stat || !TOWN_KINDS.has(stat.kind) || !population || population <= 0) return null
  const share = stat.value / population
  if (stat.value < COLLEGE_MIN_STUDENTS || share < COLLEGE_MIN_SHARE) return null
  const pct = Math.round(share * 100)
  return {
    students: stat.value,
    share,
    title: `College town · ${Math.round(stat.value).toLocaleString('en-US')} students (${pct}% of residents)`,
  }
}
