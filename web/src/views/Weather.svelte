<script lang="ts">
  import { onMount } from 'svelte'

  import { getGpsdLive } from '../lib/api'
  import type { MapView as MapViewType } from '../lib/map'
  import LayerLegends from './LayerLegends.svelte'
  import './map.css'

  // Weather view: a preset over the shared map engine, not a subsystem of its
  // own — the weather layers on by default (Data layers panel), its own
  // trailing live window with the playhead in the dock, and its own camera
  // (a lower-48 fit on first visit). Layers, clock and dock are all shell-run
  // (MapChrome / layerSync.svelte.ts); this view only shows the map and adds
  // the one control that is Weather's alone.
  let view = $state<typeof MapViewType | undefined>()

  async function centerOnVan(): Promise<void> {
    try {
      const fix = await getGpsdLive()
      if (fix.lat != null && fix.lon != null) view?.zoomTo(fix.lat, fix.lon, 7)
    } catch {
      /* no fix — leave the camera where it is */
    }
  }

  onMount(() => {
    let cancelled = false
    let hide: (() => void) | undefined
    Promise.all([import('../lib/mapHost'), import('../lib/map')]).then(([host, mod]) => {
      if (cancelled) return
      view = mod.MapView
      host.showMap('/weather')
      hide = () => host.hideMap('/weather')
    })
    return () => {
      cancelled = true
      hide?.()
    }
  })
</script>

<div class="map-region">
  <div class="map-chrome-tl">
    <button class="map-fab" title="Center the map on the van" onclick={centerOnVan}>⌖</button>
    <div class="map-legend-chips">
      <LayerLegends path="/weather" />
    </div>
  </div>
</div>
