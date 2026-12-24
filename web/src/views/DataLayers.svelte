<script lang="ts">
  import {
    FORECAST_REACHES,
    groupedLayersFor,
    isFrameLayer,
    type LayerId,
    type MapViewPath,
  } from '../lib/layerRegistry'
  import { reapply } from '../lib/labels'
  import type { MapView as MapViewType } from '../lib/map'
  import { CATEGORY_GROUPS } from '../lib/places'
  import { layers } from '../lib/stores/layers.svelte'
  import './layers.css'
  import PoiIcon from './PoiIcon.svelte'

  // The Data-layers rail-panel content, rendered from the layer registry: one
  // row per layer the routed view offers (toggle, hint, status), grouped by
  // section, plus the controls a layer owns — places' category chips and
  // density, a frame layer's opacity. A toggle only flips the view's enabled set; the
  // sync drivers (layerSync.svelte.ts) do the fetching and painting. Map
  // *style* is a separate rail panel (MapStyle.svelte); legends live on-map
  // as chips (LayerLegends.svelte). The rail owns open/close; this is
  // body-only. `view` is a prop so this never imports map.ts.
  let { view, path }: { view?: typeof MapViewType; path: MapViewPath } = $props()

  const groups = $derived(groupedLayersFor(path))

  function onToggle(id: LayerId, e: Event): void {
    layers.setOn(path, id, (e.currentTarget as HTMLInputElement).checked)
  }

  function onPlaceGroup(key: string, e: Event): void {
    layers.togglePlaceGroup(key, (e.currentTarget as HTMLInputElement).checked)
  }

  // The density slider gates the basemap's own marks (labels.ts zoom offset);
  // the places pins follow via the places driver reading labelOffset.
  function onOffset(): void {
    if (view) reapply(view, layers.labelSettings)
  }
</script>

<div class="layers-panel">
  {#each groups as group (group.key)}
    <div class="layers-section">
      <h4>{group.label}</h4>
      {#each group.layers as layer (layer.id)}
        <!-- Stops are dwell dots on the trail: no trail, nothing to show. -->
        {@const blocked = layer.id === 'stops' && !layers.isOn(path, 'track')}
        <div class="layer-row">
          <label class="label-check" class:label-check--off={blocked}>
            <input
              type="checkbox"
              checked={layers.isOn(path, layer.id)}
              disabled={blocked}
              onchange={(e) => onToggle(layer.id, e)}
            />
            {layer.icon}
            {layer.label}
          </label>
          <div class="label-hint">{layer.hint}</div>
          {#if layers.status[layer.id]}<p class="label-hint">{layers.status[layer.id]}</p>{/if}
          {#if layer.variants}
            <div class="variant-chips" role="radiogroup" aria-label={`${layer.label} period`}>
              {#each layer.variants as variant (variant.key)}
                <button
                  type="button"
                  role="radio"
                  class="variant-chip"
                  class:variant-chip--on={layers.variantOf(layer.id) === variant.key}
                  aria-checked={layers.variantOf(layer.id) === variant.key}
                  onclick={() => layers.setVariant(layer.id, variant.key)}>{variant.label}</button>
              {/each}
            </div>
          {/if}
          {#if layer.forecast}
            <div class="variant-chips" role="radiogroup" aria-label={`${layer.label} forecast reach`}>
              <span class="variant-chips-label">Forecast</span>
              {#each FORECAST_REACHES as reach (reach.ms)}
                <button
                  type="button"
                  role="radio"
                  class="variant-chip"
                  class:variant-chip--on={layers.forecastReachMs === reach.ms}
                  aria-checked={layers.forecastReachMs === reach.ms}
                  onclick={() => (layers.forecastReachMs = reach.ms)}>{reach.label}</button>
              {/each}
            </div>
          {/if}
          {#if isFrameLayer(layer)}
            <div class="label-row">
              <h4>
                Opacity <span class="label-val">{Math.round(layers.opacityOf(layer.id) * 100)}%</span>
              </h4>
              <input
                type="range"
                min="0.2"
                max="1"
                step="0.05"
                value={layers.opacityOf(layer.id)}
                oninput={(e) => layers.setOpacity(layer.id, Number(e.currentTarget.value))}
                aria-label={`${layer.label} opacity`}
              />
            </div>
          {/if}
        </div>
      {/each}
      {#if group.key === 'places'}
        <div class="layer-row">
          <h4>POI categories</h4>
          <div class="label-hint">one filter: the basemap's own marks + the Places pins</div>
          <div class="place-kinds">
            {#each CATEGORY_GROUPS as g (g.key)}
              <label class="label-check">
                <input
                  type="checkbox"
                  checked={layers.placeGroups.has(g.key)}
                  onchange={(e) => onPlaceGroup(g.key, e)}
                />
                <PoiIcon icon={g.sprite} color={g.color} size={14} />
                {g.label}
              </label>
            {/each}
          </div>
          <div class="label-row">
            <h4>POI density <span class="label-val">{layers.labelOffset}</span></h4>
            <input type="range" min="-4" max="0" step="1" bind:value={layers.labelOffset} oninput={onOffset} />
            <div class="label-hint">left = POI marks &amp; pins appear earlier / denser</div>
          </div>
        </div>
      {/if}
    </div>
  {/each}
</div>
