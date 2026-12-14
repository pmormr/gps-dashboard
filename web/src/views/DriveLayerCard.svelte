<script lang="ts">
  import {
    type CrimeTrend,
    fmtRatio,
    LAYER_COLUMNS,
    type LayerRow,
    TREND_WINDOW_YEARS,
    trendGeometry,
  } from '../lib/townStats'

  // The layer card: the current town's whole region chain (town, county,
  // metro, state, US), one row each with the figures set at that layer, plus
  // each crime figure's trail since 2000. Opened from the HUD's town readout;
  // the whole card is one button that closes it — a dash tap, no aiming.
  let {
    title,
    rows,
    trends,
    bottomPx,
    onclose,
  }: {
    title: string
    rows: LayerRow[]
    trends: CrimeTrend[]
    /** Height of the HUD bar the card sits above (px). */
    bottomPx: number
    onclose: () => void
  } = $props()

  const TREND_W = 160
  const TREND_H = 36
  /** Left margin holding the 1× tick label, and right margin for the end marker. */
  const GUTTER = 16
  const END_PAD = 4
  const PLOT_W = TREND_W - GUTTER - END_PAD

  const drawn = $derived(
    trends.flatMap((trend) => {
      const geometry = trendGeometry(trend.ratios, PLOT_W, TREND_H)
      return geometry ? [{ trend, geometry }] : []
    }),
  )
</script>

<button
  type="button"
  class="layer-card"
  style:bottom={`${bottomPx + 8}px`}
  aria-label={`Area figures for ${title} — tap to close`}
  onclick={onclose}
>
  <span class="head">
    <span class="name">{title}</span>
    <span class="close" aria-hidden="true">✕</span>
  </span>

  <span class="grid" style:--cols={LAYER_COLUMNS.length}>
    <span class="col col--name"></span>
    {#each LAYER_COLUMNS as column (column)}
      <span class="col">{column}</span>
    {/each}
    {#each rows as row (row.regionId)}
      <span class="layer"><span class="tag">{row.tag}</span> {row.name}</span>
      {#each row.cells as cell, i (i)}
        <span class="val" class:val--none={cell == null} class:val--us={row.kind === 'us'}
          >{cell ?? '·'}</span
        >
      {/each}
    {/each}
  </span>

  {#if drawn.length}
    <span class="trends">
      {#each drawn as { trend, geometry } (trend.metric)}
        <span class="trend">
          <span class="trend-k">{trend.label} · {trend.region}</span>
          <svg viewBox="0 0 {TREND_W} {TREND_H}" role="img">
            <title
              >{trend.label} crime in {trend.region}, {trend.firstYear}–{trend.lastYear}, as a
              multiple of the US rate</title
            >
            <text class="base-k" x="0" y={geometry.baseline + 3}>1×</text>
            <g transform="translate({GUTTER} 0)">
              <line class="base" x1="0" x2={PLOT_W} y1={geometry.baseline} y2={geometry.baseline} />
              <path class="line" d={geometry.path} />
              <circle class="end" cx={geometry.end.x} cy={geometry.end.y} r="3" />
            </g>
          </svg>
          <span class="trend-x">
            <span class="from">{trend.firstYear}</span>
            <span><span class="now">{fmtRatio(trend.latest)}</span> {trend.lastYear}</span>
          </span>
        </span>
      {/each}
    </span>
  {/if}

  <span class="note">
    VIOL and PROP are multiples of the US rate; the US row is offenses per 100k a year.
    {#if drawn.length}Trails are {TREND_WINDOW_YEARS}-year averages.{/if}
  </span>
</button>

<style>
  .layer-card {
    position: absolute;
    left: 50%;
    transform: translateX(-50%);
    z-index: 7;
    width: min(460px, calc(100% - 16px));
    display: flex;
    flex-direction: column;
    gap: 8px;
    padding: 10px 12px;
    border-radius: 12px;
    background: rgba(15, 23, 42, 0.94);
    border: 1px solid var(--border);
    color: var(--text);
    font: inherit;
    text-align: left;
    cursor: pointer;
    backdrop-filter: blur(6px);
    pointer-events: auto;
  }

  .head {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 8px;
  }

  .name {
    min-width: 0;
    font-size: 16px;
    font-weight: 700;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .close {
    color: var(--text-dim);
    font-size: 14px;
  }

  .grid {
    display: grid;
    grid-template-columns: minmax(0, 1fr) repeat(var(--cols), auto);
    column-gap: 8px;
    row-gap: 3px;
    align-items: baseline;
  }

  .col {
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.06em;
    color: var(--text-dim);
    text-align: right;
  }

  .layer {
    min-width: 0;
    font-size: 13px;
    font-weight: 600;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .tag {
    font-size: 9px;
    font-weight: 700;
    letter-spacing: 0.06em;
    color: var(--text-dim);
  }

  .val {
    font-size: 14px;
    font-weight: 700;
    font-variant-numeric: tabular-nums;
    text-align: right;
  }

  .val--none,
  .val--us {
    color: var(--text-dim);
  }

  .trends {
    display: flex;
    gap: 14px;
    padding-top: 6px;
    border-top: 1px solid var(--border);
  }

  .trend {
    flex: 1;
    min-width: 0;
    display: flex;
    flex-direction: column;
    gap: 2px;
  }

  .trend-k {
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.06em;
    color: var(--text-dim);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  .trend svg {
    display: block;
    width: 100%;
    height: auto;
    overflow: visible;
  }

  .base {
    stroke: var(--text-dim);
    stroke-width: 1;
    stroke-dasharray: 3 3;
    opacity: 0.7;
  }

  .base-k {
    fill: var(--text-dim);
    font-size: 8px;
    font-weight: 700;
    letter-spacing: 0.06em;
  }

  .line {
    fill: none;
    stroke: var(--accent);
    stroke-width: 2;
    stroke-linejoin: round;
    stroke-linecap: round;
  }

  .end {
    fill: var(--accent);
    stroke: rgb(15, 23, 42);
    stroke-width: 2;
  }

  .from {
    padding-left: 10%;
  }

  .trend-x {
    display: flex;
    justify-content: space-between;
    font-size: 11px;
    color: var(--text-dim);
    font-variant-numeric: tabular-nums;
  }

  .now {
    font-size: 13px;
    font-weight: 700;
    color: var(--text);
  }

  .note {
    font-size: 10px;
    line-height: 1.3;
    color: var(--text-dim);
  }
</style>
