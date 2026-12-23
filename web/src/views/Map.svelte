<script lang="ts">
  import { onMount } from 'svelte'

  import { getPointsLatest, lookupPlace } from '../lib/api'
  import { searchResultsToFC, suppressionIds } from '../lib/places'
  import { nearestByTime, type TrackPoint } from '../lib/geo'
  import { decodeFeatureId } from '../lib/icons'
  import { setSuppressedIds } from '../lib/labels'
  import type { MapView as MapViewType, BasemapPoiHit } from '../lib/map'
  import { annotations } from '../lib/stores/annotations.svelte'
  import { mainAxis } from '../lib/stores/axis.svelte'
  import { layers } from '../lib/stores/layers.svelte'
  import { selection } from '../lib/stores/selection.svelte'
  import { track } from '../lib/stores/track.svelte'
  import './map.css'
  import './annotations.css'
  import './places.css'
  import AnnotationForm from './AnnotationForm.svelte'
  import AnnotationsDrawer from './AnnotationsDrawer.svelte'
  import LayerLegends from './LayerLegends.svelte'
  import PlaceSheet from './PlaceSheet.svelte'

  // Map view: the persistent engine (mapHost.ts) + the Map-specific Svelte
  // chrome (annotations, ⊕ FAB, legends, place sheet). The engine (map.ts +
  // MapLibre, ~283 kB gz) is dynamic-imported so it's a Map-only chunk; the
  // main bundle stays small. The icon rail (data layers / style / inspect) and
  // the TimeDock overlay are shell-owned — App renders MapChrome beside this
  // view from routes.ts MAP_CHROME — so the same controls reach Drive and
  // Weather. The window fetch lives in the shared track store (driven by the
  // TimeDock). The trail and every registry layer are painted by the shell's
  // sync drivers (layerSync.svelte.ts); this view adds the Map-only paint on
  // top — annotation overlays, the search-results set, the hover ghost — and
  // the queued camera requests.
  let view = $state<typeof MapViewType | undefined>()
  let drawerOpen = $state(false)

  // Places detail sheet: the open row id (from a pin click or the Nearby
  // panel), null = closed. `placeStub` is the unresolved-basemap-mark case:
  // the tier has no row for the tapped feature (vintage skew / excluded
  // kind), so the sheet renders the tile's own attrs instead of a detail row.
  let placeId = $state<number | null>(null)
  let placeStub = $state<{ name: string; kind: string | null; lat: number; lon: number } | null>(
    null,
  )

  // A tapped basemap mark resolves through the id bridge: tile feature id →
  // OSM source_id → tier row (the same sheet a pin opens). Misses fall back
  // to the minimal stub sheet — every mark responds to touch.
  async function onBasemapPoi(hit: BasemapPoiHit): Promise<void> {
    const sourceId = hit.featureId != null ? decodeFeatureId(hit.featureId) : null
    if (sourceId) {
      try {
        const id = await lookupPlace('osm', sourceId)
        if (id != null) {
          placeStub = null
          placeId = id
          return
        }
      } catch {
        // Lookup unreachable — the stub still names what was tapped.
      }
    }
    placeId = null
    placeStub = { name: hit.name ?? 'Unnamed place', kind: hit.kind, lat: hit.lat, lon: hit.lon }
  }

  onMount(() => {
    let cancelled = false
    let hide: (() => void) | undefined
    Promise.all([import('../lib/mapHost'), import('../lib/map')]).then(([host, mod]) => {
      if (cancelled) return
      view = mod.MapView
      host.showMap('/map')
      hide = () => host.hideMap('/map')
      // Pin taps open the detail sheet (the engine only hands back the row id).
      mod.MapView.onPlaceClick((id) => {
        placeStub = null
        placeId = id
      })
      // Basemap marks are tap targets too — resolved via the id bridge.
      mod.MapView.onBasemapPoiClick((hit) => void onBasemapPoi(hit))
    })
    annotations.reload()
    return () => {
      cancelled = true
      view?.clearGhost()
      hide?.()
    }
  })

  /** Nearest loaded point by time — binary search over the canonical (fixed-width
   * ms-UTC, lexicographically ordered) timestamps, cheap enough for hover-rate calls. */
  function nearestByTimeFast(points: TrackPoint[], ms: number): TrackPoint | null {
    if (!points.length) return null
    const iso = new Date(ms).toISOString()
    let lo = 0
    let hi = points.length - 1
    while (lo < hi) {
      const mid = (lo + hi) >> 1
      if (points[mid].timestamp < iso) lo = mid + 1
      else hi = mid
    }
    const after = points[lo]
    const before = points[lo - 1]
    if (!before) return after
    const dAfter = Math.abs(new Date(after.timestamp).getTime() - ms)
    const dBefore = Math.abs(new Date(before.timestamp).getTime() - ms)
    return dBefore <= dAfter ? before : after
  }

  // Time → space: a ghost dot where the van was at the hovered strip moment,
  // or — with nothing hovered — at a scrubbed playhead, which ties the frame
  // layers' instant to the trail ("the weather when I drove this").
  $effect(() => {
    if (!view) return
    const ms = track.hoverMs ?? (mainAxis.playhead.parked ? null : mainAxis.instant)
    const p = ms != null ? nearestByTimeFast(track.points, ms) : null
    if (p) view.setGhost(p.lat, p.lon)
    else view.clearGhost()
  })

  // A zoom queued by the Places view's "Show on map" — consume it once the
  // engine is up and the window fetch has settled. The loading gate makes the
  // destination zoom the *last* camera move, and clearing `refit` stops the
  // track driver's pending refit from snapping the camera back to the trail.
  $effect(() => {
    if (!view || !layers.pendingZoom || track.loading) return
    const { lat, lon, zoom } = layers.pendingZoom
    layers.pendingZoom = null
    // The destination zoom supersedes the pending trail refit for good — the
    // next live tick recomputes refit anyway.
    track.refit = false
    view.zoomTo(lat, lon, zoom)
  })

  // Search-results overlay: render the pushed result set (store-held, so it
  // survives route remounts and the engine re-receives it on every Map visit).
  // Result rows suppress their basemap twins like browse pins do.
  $effect(() => {
    if (!view) return
    const rows = layers.searchResults ?? []
    view.setSearchResultsData(searchResultsToFC(rows))
    setSuppressedIds(view, 'search', suppressionIds(rows))
  })

  // The result set's fit-bounds request — same consume discipline as
  // pendingZoom (engine up, window fetch settled, refit superseded).
  $effect(() => {
    if (!view || !layers.pendingFit || track.loading) return
    const coords = layers.pendingFit
    layers.pendingFit = null
    track.refit = false
    view.fitToCoords(coords)
  })

  // Annotation overlays (map pins for points, range bands for ranges) against the
  // loaded points. Reactive: runs when the points or the annotation list change
  // (created/deleted/edited — no refetch). Timestamp strings are canonical
  // fixed-width ms-UTC, so lexicographic compares order correctly. The strip's
  // annotation ticks are the TimeDock's job.
  $effect(() => {
    if (!view) return
    view.clearAnnotations()
    const pts = track.points
    if (!pts.length) return
    const winStart = pts[0].timestamp
    const winEnd = pts.at(-1)!.timestamp
    for (const a of annotations.list) {
      if (a.end_time) {
        if (a.start_time > winEnd || a.end_time < winStart) continue
        const segment = pts.filter((p) => p.timestamp >= a.start_time && p.timestamp <= a.end_time!)
        if (segment.length >= 2) view.addRangeOverlay(segment, a.name)
      } else {
        if (a.start_time < winStart || a.start_time > winEnd) continue
        const nearest = nearestByTime(pts, new Date(a.start_time))
        if (nearest) view.addPinOverlay(nearest.lat, nearest.lon, a.name)
      }
    }
  })

  // Recenter the map on the latest *raw* fix (the true current position).
  async function zoomToCurrent(): Promise<void> {
    try {
      const pt = await getPointsLatest()
      if (pt && pt.lat != null && pt.lon != null) view?.zoomTo(pt.lat, pt.lon, 17)
    } catch {
      /* no fix available — ignore */
    }
  }
</script>

<div class="map-region">
  <div class="map-chrome-tl">
    <button class="map-ann-toggle" class:active={drawerOpen} onclick={() => (drawerOpen = !drawerOpen)}>
      <span>📍 Annotations</span>
      {#if annotations.count}<span class="ann-count">{annotations.count}</span>{/if}
    </button>
    <button class="map-fab" title="Zoom to current location" onclick={zoomToCurrent}>⊕</button>

    <!-- On-map legends, visible only while that layer is on. -->
    <div class="map-legend-chips">
      {#if layers.searchResults}
        <div class="legend-chip legend-chip-results">
          <span class="legend-chip-icon">🔎</span>
          <span class="legend-chip-item"
            ><span class="legend-swatch legend-swatch-results"></span
            >{layers.searchResultsLabel} · {layers.searchResults.length}</span>
          <button
            type="button"
            class="legend-chip-clear"
            title="Clear search results"
            aria-label="Clear search results"
            onclick={() => (layers.searchResults = null)}>✕</button>
        </div>
      {/if}
      <LayerLegends path="/map" />
    </div>
  </div>

</div>

<AnnotationsDrawer bind:open={drawerOpen} />
<AnnotationForm />
{#if placeId != null || placeStub}
  <PlaceSheet
    id={placeId}
    stub={placeStub}
    {view}
    onClose={() => {
      placeId = null
      placeStub = null
    }}
    onOpenPlace={(pid) => {
      placeStub = null
      placeId = pid
    }}
  />
{/if}
