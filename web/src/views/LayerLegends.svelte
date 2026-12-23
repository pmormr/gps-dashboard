<script lang="ts">
  import { layerDef, type LayerId, type MapViewPath } from '../lib/layerRegistry'
  import { LIVE_COLOR, MODE_COLORS, MODE_LEGEND } from '../lib/phone'
  import { CATEGORY_GROUPS } from '../lib/places'
  import { layers } from '../lib/stores/layers.svelte'
  import PoiIcon from './PoiIcon.svelte'

  // On-map legend chips for the routed view's enabled layers — one chip per
  // layer that has a legend, shown only while that layer is on. Static
  // swatches come from the registry; the phone (color-by-mode) and places
  // (selected category groups) legends are built here from their own tables.
  let { path }: { path: MapViewPath } = $props()

  /** Legend-bearing layers, in chip order. */
  const LEGEND_LAYERS: readonly LayerId[] = ['drone', 'phone', 'phoneLive', 'places']

  const shown = $derived(LEGEND_LAYERS.filter((id) => layers.isOn(path, id)).map(layerDef))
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
