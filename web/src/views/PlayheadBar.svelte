<script lang="ts">
  import { onMount } from 'svelte'

  import type { LayerDef, MapViewPath } from '../lib/layerRegistry'
  import type { DeckLoadStats, MapView as MapViewType } from '../lib/map'
  import type { TimeAxis } from '../lib/stores/axis.svelte'
  import { formatBytes, frameAgeLabel, frameDateLabel, frameTimeLabel } from '../lib/weather'

  // The playhead's controls, shown in the TimeDock while the view has a frame
  // layer on: step / play, a continuous scrub track across the window with
  // one coverage lane per frame layer (holes = no data captured), the instant
  // readout, and each layer's state at the playhead. The playhead is an
  // instant inside the dock's window — parked at its end until scrubbed or
  // played; ⏭ parks it again.
  let {
    axis,
    view,
    labels = false,
  }: {
    axis: TimeAxis
    view: MapViewPath
    /** Print the window's start/end under the track (docks without the GPS strip). */
    labels?: boolean
  } = $props()

  const frameLayers = $derived(axis.frameLayers(view))
  const win = $derived(axis.window)
  const instant = $derived(axis.instant)
  const playhead = $derived(axis.playhead)

  let nowMs = $state(Date.now())
  let stats = $state<DeckLoadStats>({ pending: 0, tiles: 0, bytes: 0 })
  let track = $state<HTMLElement>()
  let dragging = false

  /** A window instant as a percentage across the track. */
  function pct(ms: number): number {
    const span = win.to - win.from
    return span > 0 ? Math.min(100, Math.max(0, ((ms - win.from) / span) * 100)) : 100
  }

  function seekTo(clientX: number): void {
    if (!track) return
    const box = track.getBoundingClientRect()
    const frac = Math.min(1, Math.max(0, (clientX - box.left) / box.width))
    playhead.playing = false
    playhead.seek(win.from + frac * (win.to - win.from))
  }

  function onPointerDown(e: PointerEvent): void {
    dragging = true
    track?.setPointerCapture(e.pointerId)
    seekTo(e.clientX)
  }

  function onPointerMove(e: PointerEvent): void {
    if (dragging) seekTo(e.clientX)
  }

  function onPointerUp(): void {
    dragging = false
  }

  function onKeyDown(e: KeyboardEvent): void {
    if (e.key === 'ArrowLeft') axis.step(view, -1)
    else if (e.key === 'ArrowRight') axis.step(view, 1)
    else return
    e.preventDefault()
  }

  function windowLabel(ms: number): string {
    return new Date(ms).toLocaleString([], {
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    })
  }

  /** One layer's state at the playhead, as a short chip. */
  function chip(layer: LayerDef): { text: string; tone: 'ok' | 'dim' | 'bad' } {
    const status = axis.statusOf(layer)
    switch (status.kind) {
      case 'loading':
        return { text: 'loading…', tone: 'dim' }
      case 'failed':
        return { text: 'unavailable', tone: 'bad' }
      case 'empty':
        return { text: 'none captured in this window', tone: 'dim' }
      case 'shown':
        if (axis.isForecast(layer, status.frame)) {
          return { text: `forecast ${frameTimeLabel(status.frame)}`, tone: 'ok' }
        }
        return axis.live
          ? { text: frameAgeLabel(status.frame, nowMs), tone: 'ok' }
          : { text: frameTimeLabel(status.frame), tone: 'ok' }
      case 'gap':
        // Past now, a layer with nothing to show has no forecast — that is
        // not a capture hole.
        if (instant > axis.selection.range.to.getTime()) return { text: 'no forecast', tone: 'dim' }
        return {
          text: status.gap
            ? `none captured ${frameTimeLabel(status.gap.from)}–${frameTimeLabel(status.gap.to)}`
            : 'none captured',
          tone: 'dim',
        }
    }
  }

  onMount(() => {
    let cancelled = false
    let mapView: typeof MapViewType | undefined
    const onStats = (next: DeckLoadStats): void => {
      stats = next
    }
    import('../lib/map').then((mod) => {
      if (cancelled) return
      mapView = mod.MapView
      mapView.onDeckLoad(onStats)
    })
    const timer = setInterval(() => (nowMs = Date.now()), 30_000)
    return () => {
      cancelled = true
      clearInterval(timer)
      mapView?.offDeckLoad(onStats)
    }
  })
</script>

<div class="ph-bar">
  <div class="ph-row">
    <button
      type="button"
      class="ph-btn ph-step"
      onclick={() => axis.step(view, -1)}
      aria-label="Previous frame"
      title="Step back one frame">‹</button>
    <button
      type="button"
      class="ph-btn"
      onclick={() => (playhead.playing = !playhead.playing)}
      aria-label={playhead.playing ? 'Pause' : 'Play'}
      title={playhead.playing ? 'Pause' : 'Play the window as a loop'}>{playhead.playing ? '❚❚' : '▶'}</button>
    <button
      type="button"
      class="ph-btn ph-step"
      onclick={() => axis.step(view, 1)}
      aria-label="Next frame"
      title="Step forward one frame">›</button>

    <div
      class="ph-track"
      bind:this={track}
      role="slider"
      tabindex="0"
      aria-label="Playhead"
      aria-valuemin={win.from}
      aria-valuemax={win.to}
      aria-valuenow={instant}
      aria-valuetext={frameDateLabel(instant)}
      onpointerdown={onPointerDown}
      onpointermove={onPointerMove}
      onpointerup={onPointerUp}
      onpointercancel={onPointerUp}
      onkeydown={onKeyDown}
    >
      {#each frameLayers as layer (layer.id)}
        <div class="ph-lane" title={`${layer.label} coverage`}>
          {#each axis.gapsOf(layer) as gap (gap.from)}
            <span
              class="ph-gap"
              style:left={`${pct(gap.from)}%`}
              style:width={`${pct(gap.to) - pct(gap.from)}%`}
            ></span>
          {/each}
        </div>
      {/each}
      {#if nowMs > win.from && nowMs < win.to}
        <span class="ph-now" style:left={`${pct(nowMs)}%`} title="Now"></span>
      {/if}
      <span class="ph-thumb" style:left={`${pct(instant)}%`}></span>
    </div>

    <button
      type="button"
      class="ph-btn ph-step"
      class:ph-btn--on={playhead.parked}
      onclick={() => playhead.park()}
      aria-label="Park the playhead at the end of the window"
      title={axis.reachMs ? 'Jump back to now' : 'Jump to the end of the window'}>⏭</button>
  </div>

  {#if labels}
    <div class="ph-labels">
      <span>{windowLabel(win.from)}</span>
      <span>{windowLabel(win.to)}</span>
    </div>
  {/if}

  <div class="ph-readout">
    <span class="ph-time">{frameTimeLabel(instant)}</span>
    <span class="ph-date">{axis.live ? 'live' : frameDateLabel(instant)}</span>
    <span class="ph-chips">
      {#each frameLayers as layer (layer.id)}
        {@const state = chip(layer)}
        <span class="ph-chip ph-chip--{state.tone}">{layer.icon} {state.text}</span>
      {/each}
    </span>
    {#if stats.pending || stats.bytes}
      <span
        class="ph-load"
        class:ph-load--busy={stats.pending > 0}
        title="Frame tiles — loading now · downloaded since the layer came on"
      >
        {#if stats.pending}↓{stats.pending} · {/if}{formatBytes(stats.bytes)}
      </span>
    {/if}
    <button
      type="button"
      class="ph-speed"
      onclick={() => playhead.cycleSpeed()}
      aria-label="Playback speed"
      title="Playback speed">{playhead.speed.label}</button>
  </div>
</div>

<style>
  .ph-bar {
    display: flex;
    flex-direction: column;
    gap: 4px;
  }
  .ph-row {
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .ph-btn {
    flex: none;
    width: 34px;
    height: 34px;
    border-radius: 50%;
    border: 1px solid var(--border);
    background: var(--surface-2);
    color: var(--text);
    font-size: 0.85rem;
    line-height: 1;
    cursor: pointer;
  }
  .ph-btn:hover {
    border-color: var(--accent);
  }
  .ph-step {
    width: 28px;
    height: 28px;
    font-size: 1.05rem;
    color: var(--text-dim);
  }
  .ph-btn--on {
    color: var(--accent);
    border-color: var(--accent);
  }
  /* The scrub track: one lane per frame layer, stacked; covered time reads as
     the accent color and a hole in the capture as the bare track. */
  .ph-track {
    position: relative;
    flex: 1;
    min-width: 0;
    display: flex;
    flex-direction: column;
    justify-content: center;
    gap: 2px;
    min-height: 28px;
    padding: 0;
    cursor: pointer;
    touch-action: none;
  }
  .ph-lane {
    position: relative;
    height: 6px;
    border-radius: 3px;
    background: var(--accent);
    opacity: 0.75;
    overflow: hidden;
  }
  .ph-gap {
    position: absolute;
    top: 0;
    bottom: 0;
    background: var(--surface-2);
  }
  .ph-now {
    position: absolute;
    top: 2px;
    bottom: 2px;
    width: 1px;
    background: var(--text-dim);
  }
  .ph-thumb {
    position: absolute;
    top: 50%;
    width: 14px;
    height: 14px;
    margin: -7px 0 0 -7px;
    border-radius: 50%;
    background: var(--text);
    border: 2px solid var(--accent);
    box-shadow: 0 1px 4px rgba(0, 0, 0, 0.5);
    pointer-events: none;
  }
  .ph-labels {
    display: flex;
    justify-content: space-between;
    padding: 0 36px 0 112px;
    font-size: 11px;
    color: var(--text-dim);
  }
  .ph-readout {
    display: flex;
    align-items: baseline;
    gap: 8px;
    flex-wrap: wrap;
  }
  .ph-time {
    font-size: 1.05rem;
    font-weight: 700;
    color: var(--text);
    font-variant-numeric: tabular-nums;
  }
  .ph-date {
    font-size: 0.75rem;
    color: var(--text-dim);
  }
  .ph-chips {
    display: flex;
    gap: 6px;
    flex: 1;
    min-width: 0;
    flex-wrap: wrap;
  }
  .ph-chip {
    font-size: 0.75rem;
    white-space: nowrap;
  }
  .ph-chip--ok {
    color: var(--text);
  }
  .ph-chip--dim {
    color: var(--text-dim);
  }
  .ph-chip--bad {
    color: #f87171;
  }
  .ph-load {
    font-size: 0.72rem;
    color: var(--text-dim);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }
  .ph-load--busy {
    color: var(--accent);
  }
  .ph-speed {
    padding: 3px 9px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--surface-2);
    color: var(--text-dim);
    font: inherit;
    font-size: 0.75rem;
    cursor: pointer;
  }
  .ph-speed:hover {
    border-color: var(--accent);
    color: var(--text);
  }
</style>
