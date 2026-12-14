/**
 * The Drive HUD's area-statistics readout: compact formatting and the ordered
 * cells shown beside the current town's population. Pure — the view owns the
 * fetch (`getPlaceStats`).
 */

import type { HeadlineStat, PlaceStatsResponse, RegionLayer } from './api'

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

/** Column headers of the layer card, in order — the readout's own labels. */
export const LAYER_COLUMNS: readonly string[] = CELLS.map((spec) => spec.label)

/** Short tag per region kind, shown ahead of the layer's name. */
const LAYER_TAGS: Readonly<Record<string, string>> = {
  place: 'TOWN',
  cousub: 'TOWN',
  county: 'CO',
  metro: 'METRO',
  state: 'ST',
  us: 'US',
}

/** One row of the layer card: a region of the town's chain and its own figures. */
export interface LayerRow {
  regionId: string
  kind: string
  tag: string
  name: string
  /** One entry per {@link LAYER_COLUMNS} column; null where the region has no figure. */
  cells: (string | null)[]
}

function layerCell(
  spec: CellSpec,
  layer: RegionLayer,
  stats: PlaceStatsResponse,
  month: string,
): string | null {
  const stat = layer.stats[spec.monthly ? `${spec.metric}_m${month}` : spec.metric]
  if (!stat) return null
  if (spec.as === 'dollars') return fmtDollars(stat.value)
  if (layer.kind === 'us') return Math.round(stat.value).toLocaleString('en-US')
  const us = usValue(stats, spec.metric)
  return us == null ? null : fmtRatio(stat.value / us)
}

/**
 * The layer card's rows: every region of the town's chain, nearest first,
 * each with the figures set *at that region* (nothing inherited — a blank
 * cell is how the card shows which layer a readout figure came from). Crime
 * cells are multiples of the national rate; the US row carries the rate
 * itself, per 100k residents a year. Empty when the response is missing or
 * answers for another place.
 */
export function layerRows(
  stats: PlaceStatsResponse | null,
  placeId: number,
  now: Date = new Date(),
): LayerRow[] {
  if (!stats || stats.place_id !== placeId) return []
  const month = String(now.getMonth() + 1).padStart(2, '0')
  return stats.layers.map((layer) => ({
    regionId: layer.region_id,
    kind: layer.kind,
    tag: LAYER_TAGS[layer.kind] ?? layer.kind.toUpperCase(),
    name: layer.name,
    cells: CELLS.map((spec) => layerCell(spec, layer, stats, month)),
  }))
}

/** Years pooled into each point of a crime trend. */
export const TREND_WINDOW_YEARS = 3

/** A crime metric's trail since the series began, as multiples of the national rate. */
export interface CrimeTrend {
  metric: string
  label: string
  /** The region the trail belongs to (the readout figure's own region). */
  region: string
  firstYear: number
  lastYear: number
  /** One value per calendar year from `firstYear`; null for a year with no figure. */
  ratios: (number | null)[]
  /** The latest year's value. */
  latest: number
}

/** Card titles of the metrics that carry a yearly trail. */
const TREND_LABELS: Readonly<Record<string, string>> = {
  violent_crime: 'VIOLENT',
  property_crime: 'PROPERTY',
}

function trend(metric: string, stats: PlaceStatsResponse): CrimeTrend | null {
  const history = stats.history[metric]
  if (!history) return null
  const us = new Map(history.us.map(([period, value]) => [Number(period), value]))
  const byYear = new Map<number, number>()
  for (const [period, value] of history.points) {
    const national = us.get(Number(period))
    if (national != null && national > 0) byYear.set(Number(period), value / national)
  }
  if (byYear.size < 2) return null
  const firstYear = Math.min(...byYear.keys())
  const lastYear = Math.max(...byYear.keys())
  const ratios: (number | null)[] = []
  for (let year = firstYear; year <= lastYear; year++) {
    if (!byYear.has(year)) {
      ratios.push(null)
      continue
    }
    const pooled: number[] = []
    for (let back = 0; back < TREND_WINDOW_YEARS; back++) {
      const ratio = byYear.get(year - back)
      if (ratio != null) pooled.push(ratio)
    }
    ratios.push(pooled.reduce((sum, ratio) => sum + ratio, 0) / pooled.length)
  }
  return {
    metric,
    label: TREND_LABELS[metric],
    region: stats.layers.find((layer) => layer.region_id === history.region_id)?.name ?? '',
    firstYear,
    lastYear,
    ratios,
    latest: ratios[ratios.length - 1] as number,
  }
}

/**
 * The crime trails for the layer card: each metric's yearly rate over the
 * national rate of the same year, averaged over the trailing
 * {@link TREND_WINDOW_YEARS} years that have a figure — a town of 3,000 goes
 * from 2 offenses to 7 between years, and the raw line is all noise. A year
 * the source dropped stays a gap. Empty when the response is missing or
 * answers for another place; a metric with under two usable years is skipped.
 */
export function crimeTrends(stats: PlaceStatsResponse | null, placeId: number): CrimeTrend[] {
  if (!stats || stats.place_id !== placeId) return []
  return Object.keys(TREND_LABELS).flatMap((metric) => {
    const built = trend(metric, stats)
    return built ? [built] : []
  })
}

/** A trend drawn into a `width` × `height` box: the line and where 1× sits. */
export interface TrendGeometry {
  path: string
  /** y of the national rate (1×). */
  baseline: number
  /** The latest point, for the end marker. */
  end: { x: number; y: number }
}

/**
 * Lay a trend out on a scale that always holds 1× — the national rate is the
 * reference the line is read against, so it must be on the plot. The line
 * bridges gap years. Null with fewer than two points.
 */
export function trendGeometry(
  ratios: (number | null)[],
  width: number,
  height: number,
  pad = 3,
): TrendGeometry | null {
  const points = ratios.flatMap((ratio, i) => (ratio == null ? [] : [{ i, ratio }]))
  if (points.length < 2) return null
  const values = points.map((point) => point.ratio)
  const low = Math.min(1, ...values)
  const span = Math.max(1, ...values) - low
  const x = (i: number): number => (i / (ratios.length - 1)) * width
  const y = (ratio: number): number =>
    span === 0 ? height / 2 : pad + (height - pad * 2) * (1 - (ratio - low) / span)
  const last = points[points.length - 1]
  return {
    path: points
      .map((point, k) => `${k === 0 ? 'M' : 'L'}${x(point.i).toFixed(1)} ${y(point.ratio).toFixed(1)}`)
      .join(' '),
    baseline: y(1),
    end: { x: x(last.i), y: y(last.ratio) },
  }
}
