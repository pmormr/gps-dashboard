/**
 * Persistent MapLibre host — the keep-alive seam for the map view.
 *
 * Re-creating a maplibregl.Map on every visit costs ~1s and drops tile caches, so
 * the map element is created exactly once and **kept permanently in the DOM** in a
 * body-level host; the Map route only toggles its visibility. Detaching the canvas
 * from the DOM (re-parenting) disrupts MapLibre's rendering, so we hide via
 * `display:none` and `resize()` on show instead — the well-trodden keep-alive path.
 * State (the loaded window, layers, track) lives in the Selection store, so the
 * Svelte chrome around the map is free to unmount/remount and rehydrate.
 *
 * One engine means one camera, so the host also keeps a camera per view
 * (`cameraMemory.ts`): saved on hide, restored on show — otherwise every map
 * view would open on whatever the last one left.
 */

import { CameraMemory } from './cameraMemory'
import type { MapViewPath } from './layerRegistry'
import { MapView } from './map'

let host: HTMLElement | null = null
const cameras = new CameraMemory()
let shown: MapViewPath | null = null
const waiters: { view: MapViewPath; resolve: () => void }[] = []

/** Create the body-level host + engine and initialise MapLibre, once. */
function ensureHost(): HTMLElement {
  if (!host) {
    host = document.createElement('div')
    // Starts off-screen (--off) until the first showMap.
    host.className = 'map-host map-host--off'
    const engine = document.createElement('div')
    engine.className = 'map-engine'
    host.appendChild(engine)
    document.body.appendChild(host)
    // Init while off-screen: a translate doesn't change layout size, so MapLibre
    // sizes correctly and begins loading tiles immediately.
    MapView.init(engine)
  }
  return host
}

/**
 * Show the map for a view (creating it on first call) on that view's camera.
 *
 * @param view The map route being entered.
 */
export function showMap(view: MapViewPath): void {
  const h = ensureHost()
  h.classList.remove('map-host--off')
  const entry = cameras.enter(view, MapView.getTerrainEnabled())
  // Jumps, never eases: the entering view's first camera command would stop()
  // an in-flight animation mid-way.
  if (entry.kind === 'restore') MapView.setCamera(entry.pose)
  else if (entry.kind === 'fit') MapView.fitToBox(entry.box)
  shown = view
  for (let i = waiters.length - 1; i >= 0; i--) {
    if (waiters[i].view === view) waiters.splice(i, 1)[0].resolve()
  }
  // Off-screen the map kept its size + GL buffer (we translate, never display:none),
  // so this is just insurance against a layout change while away.
  requestAnimationFrame(() => MapView.invalidateSize())
}

/**
 * Hide the map without destroying it. We translate it off-screen rather than
 * `display:none` it — a hidden (0×0) WebGL canvas drops its drawing buffer and
 * comes back blank; staying display:block keeps the instance rendering.
 *
 * @param view The map route being left — its camera is remembered.
 */
export function hideMap(view: MapViewPath): void {
  if (!host) return
  cameras.save(view, MapView.getCamera(), MapView.getTerrainEnabled())
  host.classList.add('map-host--off')
  if (shown === view) shown = null
}

/**
 * Resolve once the map is showing for a view, camera entry applied. The
 * shell's layer drivers wait on this so nothing they do to the camera (the
 * track's refit) can be undone by the view's own camera restore.
 *
 * @param view The map route to wait for.
 */
export function whenShown(view: MapViewPath): Promise<void> {
  if (shown === view) return Promise.resolve()
  return new Promise((resolve) => waiters.push({ view, resolve }))
}
