<script lang="ts">
  import Shell from './lib/Shell.svelte'
  import type { MapViewPath } from './lib/layerRegistry'
  import { router } from './lib/router.svelte'
  import { MAP_CHROME } from './lib/routes'
  import MapChrome from './views/MapChrome.svelte'

  const Current = $derived(router.current.component)
  // Shell-owned chrome over the shared map engine, beside the routed map view
  // (routes.ts MAP_CHROME). Keyed by path so it remounts per map route.
  const mapPath = $derived(
    router.current.path in MAP_CHROME ? (router.current.path as MapViewPath) : null,
  )
</script>

<Shell>
  <Current />
  {#if mapPath}
    {#key mapPath}
      <MapChrome chrome={MAP_CHROME[mapPath]} path={mapPath} />
    {/key}
  {/if}
</Shell>
