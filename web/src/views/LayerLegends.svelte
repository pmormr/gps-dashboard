<script lang="ts">
  import {
    isFrameLayer,
    layerDef,
    LAYERS,
    type LayerId,
    type MapViewPath,
  } from '../lib/layerRegistry'
  import { LIVE_COLOR, MODE_COLORS, MODE_LEGEND } from '../lib/phone'
  import { CATEGORY_GROUPS } from '../lib/places'
  import { layerMeta } from '../lib/stores/layerMeta.svelte'
  import { scaleRamp } from '../lib/weather'
  import { layers } from '../lib/stores/layers.svelte'
  import PoiIcon from './PoiIcon.svelte'

  // On-map legend chips for the routed view's enabled layers — one chip per
  // layer that has a legend, shown only while that layer is on. Static
  // swatches come from the registry; the phone (color-by-mode) and places
  // (selected category groups) legends are built here from their own tables.
  // A frame layer's legend is *served* with its registry entry (the class
  // colors of a server-colored layer) and drawn as one ramp: its swatches in
  // order, labeled at the ends, each class's bound on hover.
  let { path }: { path: MapViewPath } = $props()

  /** Legend-bearing layers, in chip order. */
  const LEGEND_LAYERS: readonly LayerId[] = ['drone', 'phone', 'phoneLive', 'places']

  const shown = $derived(LEGEND_LAYERS.filter((id) => layers.isOn(path, id)).map(layerDef))

  /** Enabled frame layers whose served entry carries a legend. */
  const ramps = $derived(
    LAYERS.filter((l) => isFrameLayer(l) && layers.isOn(path, l.id)).flatMap((l) => {
      const stops = layerMeta.rasterOf(layers.archiveOf(l.id))?.legend ?? []
      const variant = l.variants?.find((v) => v.key === layers.variantOf(l.id))
      return stops.length ? [{ layer: l, stops, note: variant?.label }] : []
    }),
  )

  /** Enabled value-index layers: their scale as a continuous ramp. */
  const scales = $derived(
    LAYERS.filter((l) => isFrameLayer(l) && layers.isOn(path, l.id)).flatMap((l) => {
      const scale = layerMeta.rasterOf(layers.archiveOf(l.id))?.scale
      return scale ? [{ layer: l, unit: scale.unit, ramp: scaleRamp(scale) }] : []
    }),
  )
</script>

{#each shown as layer (layer.id)}
  <div class="legend-chip">
    <span class="legend-chip-icon">{layer.icon}</span>
    {#if layer.id === 'phone'}
      {#each MODE_LEGEND as m (m.group)}
        <span class="legend-chip-item"
          ><span class="legend-swatch" style:background={MODE_COLORS[m.group]}></span>{m.label}</span>
      {/each}
    {:else if layer.id === 'phoneLive'}
      <span class="legend-chip-item"
        ><span class="legend-swatch" style:background={LIVE_COLOR}></span>{layer.label}</span>
    {:else if layer.id === 'places'}
      {#each CATEGORY_GROUPS.filter((g) => layers.placeGroups.has(g.key)) as g (g.key)}
        <span class="legend-chip-item"><PoiIcon icon={g.sprite} color={g.color} size={12} />{g.label}</span>
      {/each}
    {:else}
      {#each layer.legend ?? [] as item (item.label)}
        <span class="legend-chip-item"
          ><span class="legend-swatch" style:background={item.color}></span>{item.label}</span>
      {/each}
    {/if}
  </div>
{/each}
{#each ramps as ramp (ramp.layer.id)}
  <div class="legend-chip" title={ramp.layer.label}>
    <span class="legend-chip-icon">{ramp.layer.icon}</span>
    {#if ramp.note}<span class="legend-chip-item">{ramp.note}</span>{/if}
    <span class="legend-chip-item">{ramp.stops[0].label}</span>
    <span class="legend-ramp">
      {#each ramp.stops as stop (stop.label)}
        <span style:background={stop.color} title={`≥ ${stop.label}`}></span>
      {/each}
    </span>
    <span class="legend-chip-item">{ramp.stops[ramp.stops.length - 1].label}+</span>
  </div>
{/each}
{#each scales as item (item.layer.id)}
  <div class="legend-chip" title={item.layer.label}>
    <span class="legend-chip-icon">{item.layer.icon}</span>
    <span class="legend-chip-item">{item.ramp.low} {item.unit}</span>
    <span class="legend-ramp" style:background={item.ramp.gradient}></span>
    <span class="legend-chip-item">{item.ramp.high} {item.unit}</span>
  </div>
{/each}
