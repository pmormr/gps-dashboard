/**
 * The Layers store — single source of truth for the rail panels: the base
 * map, theme, terrain, label settings and the data-layer toggles. Map-engine
 * state (the engine receives pushes via the panels' change handlers and the
 * layer sync drivers), in contrast to the global Selection axis; a module
 * singleton, so it persists across route remounts.
 *
 * Style is engine-wide; *which data layers are on* is per view — each map
 * route owns an enabled set over the registry (`layerRegistry.ts`), so a
 * visit to Weather leaves Map's layers as they were.
 *
 * The engine (map.ts) also tracks base/theme/terrain/exaggeration. Both seed
 * from the persisted style prefs (`mapPrefs.ts`), so on a fresh load the two
 * agree and the panel never needs to read back from the engine. The style
 * slice writes back to localStorage on every change (the root effect below);
 * the data-layer toggles are deliberately session-scoped.
 */

import type { Place } from '../api'
import {
  archiveFor,
  defaultEnabled,
  FORECAST_REACHES,
  layerDef,
  type LayerId,
  layerSetView,
  type MapViewPath,
  withLayer,
} from '../layerRegistry'
import { ALL_GROUP_KEYS } from '../places'
import type { BasemapTheme, LabelSettings } from '../labels'
import {
  type BaseLayer,
  loadStylePrefs,
  mapGround,
  saveStylePrefs,
  type StylePrefs,
} from '../mapPrefs'

export type { BaseLayer }

const boot = loadStylePrefs()

/** Opacity a frame layer draws at until its slider is moved. */
const DEFAULT_LAYER_OPACITY = 0.8

class LayersStore {
  base = $state<BaseLayer>(boot.base)
  theme = $state<BasemapTheme>(boot.theme)
  refresh = $state(false)
  terrain = $state(boot.terrain)
  exaggeration = $state(boot.exaggeration)

  // Label settings (vector-only): text density + minor-road labels. The POI
  // marks themselves are governed by the shared category selection below.
  labelOffset = $state(boot.labelOffset)
  minorRoads = $state(boot.minorRoads)

  // Enabled data layers, one set per view that owns one (Drive paints Map's —
  // layerSetView). Sets are replaced, never mutated, so `$state` reacts.
  // Session-scoped by design: a reload returns every view to its defaults.
  private enabled = $state<Record<'/map' | '/weather', Set<LayerId>>>({
    '/map': defaultEnabled('/map'),
    '/weather': defaultEnabled('/weather'),
  })

  // One status line per layer, written by its sync driver (counts, "Loading…",
  // errors) and shown under the panel row. Engine-wide: one engine, one paint.
  status = $state<Partial<Record<LayerId, string>>>({})

  // Frame-layer opacity (radar and the rasters after it) — a layer control,
  // engine-wide like the paint it sets. Absent = the default.
  private opacity = $state<Partial<Record<LayerId, number>>>({})

  // How far past now a live window reaches while a forecast layer is on
  // (the axis applies it) — one setting for every view, like opacity.
  forecastReachMs = $state(FORECAST_REACHES[1].ms)

  // The chosen option of a layer with variants (rain's accumulation period)
  // — engine-wide like opacity. Absent = the layer's default.
  private variant = $state<Partial<Record<LayerId, string>>>({})

  // `placeGroups` is THE POI category selection (one control by design): the
  // same category-group chips filter the places-layer pins *and* the
  // basemap's own pois marks. Default all-on — the rank×zoom pin gate
  // (places.ts) and the tiles' per-feature min_zoom already curb map noise.
  placeGroups = $state<Set<string>>(new Set(ALL_GROUP_KEYS))
  // A zoom queued by another view ("Show on map" in Places) for Map.svelte
  // to consume once the engine is mounted — the engine may not exist yet when
  // the navigation happens.
  pendingZoom = $state<{ lat: number; lon: number; zoom: number } | null>(null)

  // Search-results overlay: a value snapshot of the Places view's result set
  // ("Show results on map") — not live; the next push replaces it, the legend
  // chip's ✕ clears it. Store-held so it survives route remounts (toggle
  // Places ↔ Map freely). pendingFit is the one-shot fit-bounds request,
  // consumed like pendingZoom.
  searchResults = $state<Place[] | null>(null)
  searchResultsLabel = $state('')
  pendingFit = $state<{ lat: number; lon: number }[] | null>(null)

  /** Whether the vector basemap (which alone has labels) is active. */
  get isVector(): boolean {
    return this.base === 'osm'
  }

  /** The persisted slice (mapPrefs.ts) — reading it tracks every field. */
  get stylePrefs(): StylePrefs {
    return {
      base: this.base,
      theme: this.theme,
      terrain: this.terrain,
      exaggeration: this.exaggeration,
      minorRoads: this.minorRoads,
      labelOffset: this.labelOffset,
    }
  }

  /** A snapshot of the label settings for applyLabels/reapply. */
  get labelSettings(): LabelSettings {
    return { offset: this.labelOffset, minorRoads: this.minorRoads, theme: this.theme }
  }

  /** A frame layer's opacity (0..1). */
  opacityOf(id: LayerId): number {
    return this.opacity[id] ?? DEFAULT_LAYER_OPACITY
  }

  /** Set a frame layer's opacity (0..1). */
  setOpacity(id: LayerId, value: number): void {
    this.opacity[id] = value
  }

  /** The chosen variant key of a layer with variants (its default until picked). */
  variantOf(id: LayerId): string | undefined {
    return this.variant[id] ?? layerDef(id).variants?.[0].key
  }

  /** Pick a layer's variant. */
  setVariant(id: LayerId, key: string): void {
    this.variant[id] = key
  }

  /** The backend archive a frame layer currently draws from. */
  archiveOf(id: LayerId): string {
    return archiveFor(layerDef(id), this.variant[id])
  }

  /** Whether a layer is on for the view (Drive reads Map's set). */
  isOn(view: MapViewPath, id: LayerId): boolean {
    return this.enabled[layerSetView(view) as '/map' | '/weather'].has(id)
  }

  /** Switch a layer for the view; a layer the view doesn't offer is ignored. */
  setOn(view: MapViewPath, id: LayerId, on: boolean): void {
    const key = layerSetView(view) as '/map' | '/weather'
    this.enabled[key] = withLayer(this.enabled[key], key, id, on)
  }

  /** Toggle a POI category group (reassigns the Set so $state reacts). */
  togglePlaceGroup(key: string, on: boolean): void {
    const next = new Set(this.placeGroups)
    if (on) next.add(key)
    else next.delete(key)
    this.placeGroups = next
  }
}

export const layers = new LayersStore()

// Write-back: one effect over the whole style slice, so no panel handler can
// forget to persist. Module-scoped root — the store outlives every component.
$effect.root(() => {
  $effect(() => {
    saveStylePrefs(layers.stylePrefs)
  })
  // The ground signal for overlay CSS (drive.css compass halo): one attribute
  // on <html>, flipped here rather than per element.
  $effect(() => {
    document.documentElement.dataset.mapGround = mapGround(layers.base, layers.theme)
  })
})
