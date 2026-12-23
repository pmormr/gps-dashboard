/**
 * Layer sync — the drivers that keep the shared map engine painted with the
 * routed view's enabled layer set.
 *
 * One driver per registry layer (`layerRegistry.ts`), each an effect of the
 * same shape: sync while the layer is on for this view, clear while it's off.
 * The shell mounts them beside every map view (`MapChrome`, keyed by route),
 * so entering a view repaints exactly its own set and nothing a previous view
 * enabled lingers on the keep-alive engine.
 *
 * Two layers are driven elsewhere on purpose: radar's frames follow the
 * Weather view's own scrubber until the shared playhead exists, and Drive is
 * passive — it shows what Map painted under a follow camera, so here it only
 * clears what Map's set has off (a live places sync would refetch on every
 * frame of the follow loop's camera).
 */

import { untrack } from 'svelte'

import { setDroneEnabled } from './drone'
import { errMsg } from './errors'
import { emptyFC, nearestByTime } from './geo'
import { setPoiCategories, setSuppressedIds } from './labels'
import type { LayerId, MapViewPath } from './layerRegistry'
import type { MapView as MapViewType } from './map'
import { clearPhone, clearPhoneLive, syncPhone, syncPhoneLive } from './phone'
import { clearPlaces, expandGroups, syncPlaces } from './places'
import { annotations } from './stores/annotations.svelte'
import { layers } from './stores/layers.svelte'
import { selection } from './stores/selection.svelte'
import { track } from './stores/track.svelte'
import { clearWarnings, loadWarnings } from './weather'

type View = typeof MapViewType

/** How often the phone live tier re-reads while on (the Pi pulls 5-minutely). */
const PHONE_LIVE_REFRESH_MS = 60_000

/** How often the warnings snapshot re-reads while on (the fetcher's own tick). */
const WARNINGS_REFRESH_MS = 5 * 60_000

/** Write a layer's panel status line without subscribing the calling effect. */
function setStatus(id: LayerId, text: string): void {
  untrack(() => {
    layers.status[id] = text
  })
}

/** Clear every layer Map's set has off — Drive's whole contribution. */
function clearDisabled(view: View, path: MapViewPath): void {
  if (!layers.isOn(path, 'track')) view.clearTrack()
  view.setStopsVisible(layers.isOn(path, 'stops'))
  if (!layers.isOn(path, 'phone')) clearPhone(view)
  if (!layers.isOn(path, 'phoneLive')) clearPhoneLive(view)
  if (!layers.isOn(path, 'drone')) void setDroneEnabled(view, false)
  if (!layers.isOn(path, 'places')) clearPlaces(view)
  if (!layers.isOn(path, 'warnings')) clearWarnings(view)
}

/**
 * Register the layer drivers for one map view. Call during component
 * initialisation (the effects bind to the calling component's lifetime).
 *
 * @param getView Reactive getter for the engine façade (undefined until the
 *   map chunk has loaded).
 * @param path The routed map view the drivers paint for.
 */
export function mountLayerSync(getView: () => View | undefined, path: MapViewPath): void {
  // The POI category selection also filters the basemap's own marks — a
  // style-level setting, so it applies on every map view, not per layer set.
  $effect(() => {
    const view = getView()
    if (!view) return
    setPoiCategories(view, new Set(expandGroups(layers.placeGroups)))
  })

  if (path === '/drive') {
    $effect(() => {
      const view = getView()
      if (view) clearDisabled(view, path)
    })
    return
  }

  // Map-only paint that is not a registry layer (annotation overlays, the
  // search-results set): Map re-pushes both on every visit, so any other
  // view starts by wiping them.
  if (path !== '/map') {
    $effect(() => {
      const view = getView()
      if (!view) return
      view.clearAnnotations()
      view.setSearchResultsData(emptyFC())
      setSuppressedIds(view, 'search', [])
    })
  }

  // GPS track — the shared track store's window. The camera refits once per
  // window fetch, not per mount: `refit` is consumed here, so returning to a
  // view keeps its remembered camera (mapHost). A queued destination zoom
  // (pendingZoom/pendingFit) outranks the refit — the user asked to see a
  // place, not the trail. Both reads are untracked: consuming a request must
  // not re-run this effect.
  $effect(() => {
    const view = getView()
    if (!view) return
    const pts = track.points
    if (!layers.isOn(path, 'track') || !pts.length) {
      view.clearTrack()
    } else {
      const fit = untrack(
        () => track.refit && layers.pendingZoom == null && layers.pendingFit == null,
      )
      view.showTrack(pts, { gaps: track.gaps, fitBounds: fit })
      if (fit) {
        untrack(() => {
          track.refit = false
        })
      }
    }
    // A point annotation was just clicked: recentre on its nearest fix now
    // that the reframed window's points have landed.
    if (path === '/map' && pts.length && annotations.pendingPan) {
      const nearest = nearestByTime(pts, annotations.pendingPan)
      annotations.pendingPan = null
      if (nearest) view.zoomTo(nearest.lat, nearest.lon, 14)
    }
  })

  // Stops ride the track's data; the row only gates their visibility.
  $effect(() => {
    getView()?.setStopsVisible(layers.isOn(path, 'stops'))
  })

  // Phone history follows the selection window. `range` is read only while
  // the layer is on, so an off layer doesn't refetch on every scrub.
  $effect(() => {
    const view = getView()
    if (!view) return
    if (!layers.isOn(path, 'phone')) {
      clearPhone(view)
      setStatus('phone', '')
      return
    }
    const range = selection.range
    setStatus('phone', 'Loading…')
    syncPhone(view, range.from.toISOString(), range.to.toISOString())
      .then((label) => {
        if (label) setStatus('phone', label)
      })
      .catch((err) => setStatus('phone', `Error: ${errMsg(err)}`))
  })

  // Phone live tier: window-following like the history layer, plus a refresh
  // while on so the latest-fix marker tracks the Pi's pull.
  $effect(() => {
    const view = getView()
    if (!view) return
    if (!layers.isOn(path, 'phoneLive')) {
      clearPhoneLive(view)
      setStatus('phoneLive', '')
      return
    }
    const range = selection.range
    const run = (): void => {
      syncPhoneLive(view, range.from.toISOString(), range.to.toISOString())
        .then((label) => {
          if (label) setStatus('phoneLive', label)
        })
        .catch((err) => setStatus('phoneLive', `Error: ${errMsg(err)}`))
    }
    setStatus('phoneLive', 'Loading…')
    run()
    const timer = setInterval(run, PHONE_LIVE_REFRESH_MS)
    return () => clearInterval(timer)
  })

  // Drone flights: every flight at once, independent of the window.
  $effect(() => {
    const view = getView()
    if (!view) return
    const on = layers.isOn(path, 'drone')
    if (on) setStatus('drone', 'Loading…')
    setDroneEnabled(view, on)
      .then((label) => {
        if (label || !on) setStatus('drone', on ? label : '')
      })
      .catch((err) => setStatus('drone', `Error: ${errMsg(err)}`))
  })

  // Places follow the *viewport*: refetch when the toggle, the group filter,
  // the density slider, or the camera (placesRev) changes — the rank×zoom pin
  // gate applies inside syncPlaces. Groups/rev/offset are read only while the
  // layer is on, so an off layer costs nothing per pan.
  let placesRev = $state(0)
  const onPlacesMoved = (): void => {
    placesRev++
  }
  $effect(() => {
    const view = getView()
    if (!view) return
    if (!layers.isOn(path, 'places')) {
      clearPlaces(view)
      setStatus('places', '')
      return
    }
    view.onMoveEnd(onPlacesMoved)
    void placesRev
    const categories = expandGroups(layers.placeGroups)
    syncPlaces(view, view.getBbox(), view.getZoom(), categories, layers.labelOffset)
      .then((label) => {
        if (label) setStatus('places', label)
      })
      .catch((err) => setStatus('places', `Error: ${errMsg(err)}`))
    return () => view.offMoveEnd(onPlacesMoved)
  })

  // Watches & warnings: the keep-latest snapshot, re-read on the fetcher's
  // tick so a long session drops expired polygons.
  $effect(() => {
    const view = getView()
    if (!view) return
    if (!layers.isOn(path, 'warnings')) {
      clearWarnings(view)
      setStatus('warnings', '')
      return
    }
    const run = (): void => {
      loadWarnings(view, Date.now())
        .then((result) => {
          if (result) setStatus('warnings', `${result.count} active`)
        })
        .catch(() => setStatus('warnings', 'Unavailable'))
    }
    run()
    const timer = setInterval(run, WARNINGS_REFRESH_MS)
    return () => clearInterval(timer)
  })
}
