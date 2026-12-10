/**
 * The Drive HUD's area-statistics readout: compact dollar formatting and the
 * ordered cells shown beside the current town's population. Pure — the view
 * owns the fetch (`getPlaceStats`).
 */

import type { HeadlineStat, PlaceStatsResponse } from './api'

/** One readout cell: a short label and a compact value. */
export interface StatCell {
  metric: string
  label: string
  text: string
  /** The figure belongs to a wider region than the town (its county, state…). */
  wide: boolean
  /** Hover/long-press text naming the region, source and period. */
  title: string
}

/** Readout order and labels; a metric the response lacks is skipped. */
const CELLS: readonly { metric: string; label: string }[] = [
  { metric: 'income', label: 'INC' },
  { metric: 'home_value', label: 'HOME' },
]

/** Compact dollars: $950 · $86k · $498k · $1.4M. */
export function fmtDollars(n: number): string {
  const v = Math.max(0, n)
  if (v < 1000) return `$${Math.round(v)}`
  if (v < 999_500) return `$${Math.round(v / 1000)}k`
  return `$${(v / 1_000_000).toFixed(1)}M`
}

function cell(metric: string, label: string, stat: HeadlineStat): StatCell {
  const wide = stat.kind !== 'place'
  return {
    metric,
    label,
    text: `${wide ? '~' : ''}${fmtDollars(stat.value)}`,
    wide,
    title: `${stat.name} · ${stat.source.toUpperCase()} ${stat.period}`,
  }
}

/**
 * The cells to show for a stats response, in readout order. Empty when the
 * response is missing or answers for a different place than `placeId` (a
 * fetch for the previous town that landed late).
 */
export function statCells(stats: PlaceStatsResponse | null, placeId: number): StatCell[] {
  if (!stats || stats.place_id !== placeId) return []
  return CELLS.flatMap(({ metric, label }) => {
    const stat = stats.stats[metric]
    return stat ? [cell(metric, label, stat)] : []
  })
}
