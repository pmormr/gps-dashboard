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
 * Frame layers (radar and the rasters after it) get a second kind of driver:
 * each loads the frame index for the view's window and shows the one frame
 * answering the playhead, and a single clock advances the playhead while
 * playing — only between landed swaps, across every enabled deck, so a slow
 * link slows the loop instead of dropping frames.
 *
 * Drive is passive on purpose — it shows what Map painted under a follow
 * camera, so here it only clears what Map's set has off (a live places sync
 * would refetch on every frame of the follow loop's camera).
 */

import type { Feature } from 'geojson'
import { untrack } from 'svelte'

import { getWeatherFrames, getWeatherValue } from './api'
import { setDroneEnabled } from './drone'
import { errMsg } from './errors'
import { mergeForecast, nearestIndex } from './frameClock'
import { emptyFC, nearestByTime } from './geo'
import { setPoiCategories, setSuppressedIds } from './labels'
import {
  deckSlot,
  isFrameLayer,
  LAYERS,
  type LayerDef,
  type LayerId,
  type MapViewPath,
} from './layerRegistry'
import type { MapView as MapViewType } from './map'
import { clearPhone, clearPhoneLive, syncPhone, syncPhoneLive } from './phone'
import { clearPlaces, expandGroups, syncPlaces } from './places'
import { annotations } from './stores/annotations.svelte'
import { axisFor, layerClock, type TimeAxis } from './stores/axis.svelte'
import { layerMeta } from './stores/layerMeta.svelte'
import { layers } from './stores/layers.svelte'
import { selection } from './stores/selection.svelte'
import { track } from './stores/track.svelte'
import {
  alertSetKey,
  alertsAt,
  clearWarnings,
  type FrameRange,
  valuePopupHtml,
  LOADED_FRAME_CAP,
  loadWarningHistory,
  loadWarnings,
  needsRecenter,
  PLAYBACK_LOOKAHEAD,
  RECENTER_MARGIN,
  sliceRange,
} from './weather'

type View = typeof MapViewType

/** How often the phone live tier re-reads while on (the Pi pulls 5-minutely). */
const PHONE_LIVE_REFRESH_MS = 60_000

/** How often the warnings snapshot re-reads while on (the fetcher's own tick). */
const WARNINGS_REFRESH_MS = 5 * 60_000

/** Throttle for recentering a deck's loaded neighborhood on the playhead. */
const RECENTER_THROTTLE_MS = 150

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
  view.setBordersVisible(layers.isOn(path, 'borders'))
  if (!layers.isOn(path, 'phone')) clearPhone(view)
  if (!layers.isOn(path, 'phoneLive')) clearPhoneLive(view)
  if (!layers.isOn(path, 'drone')) void setDroneEnabled(view, false)
  if (!layers.isOn(path, 'places')) clearPlaces(view)
  if (!layers.isOn(path, 'warnings')) clearWarnings(view)
  for (const def of LAYERS) {
    if (isFrameLayer(def) && !layers.isOn(path, def.id)) {
      view.setDeckHidden(layers.archiveOf(def.id), true)
      if (def.forecast) view.setDeckHidden(def.forecast, true)
    }
  }
}

/**
 * Drive one frame layer's deck for a view: load the window's frame index,
 * keep a neighborhood of it around the playhead loaded as raster sources, and
 * show the frame the axis resolves.
 *
 * Off in this view is not the same as torn down: a deck another view loaded
 * is only *hidden* here, so returning to that view repaints from resident
 * tiles; the deck is removed when the layer is switched off where it was on.
 *
 * The deck is keyed by the layer's *archive* — the backend layer its frames
 * come from — which for a layer with variants (rain's period) follows the
 * panel's choice: picking another variant drops the old archive's deck and
 * frame list and loads the new one's.
 *
 * A row with a `forecast` archive draws from two decks in one slot: its
 * frame list is the observed frames continued by the forecast's
 * (`mergeForecast`), and each frame is loaded into, and shown from, the deck
 * of the archive that owns it. Crossing from the last observed frame to the
 * first forecast one hides one deck as the other's frame is requested, so an
 * unprimed crossing can show nothing for the moment the tiles take.
 *
 * @param getView Reactive getter for the engine façade.
 * @param path The routed map view.
 * @param axis The view's time axis.
 * @param def The frame layer (its clock is served — `layerMeta`).
 */
function mountFrameLayer(
  getView: () => View | undefined,
  path: MapViewPath,
  axis: TimeAxis,
  def: LayerDef,
): void {
  const id = def.id
  const forecast = def.forecast
  let wasOn = false
  let token = 0
  let lastArchive: string | null = null

  /** The archives this row draws from: its own, then its forecast's. */
  const archivesOf = (archive: string): string[] => (forecast ? [archive, forecast] : [archive])

  // The frame index for the window. Reaches back one max-age past the left
  // edge so the frame already true at the window's start resolves. Re-runs on
  // every window change, including a live window's 30 s tick — and once the
  // served clock lands, before which there is no max age to reach back by.
  $effect(() => {
    const view = getView()
    if (!view) return
    const archive = layers.archiveOf(id)
    if (archive !== lastArchive) {
      // Another variant was picked (here or on another view): its decks go,
      // and the frame list of the old archive must not drive the new one.
      for (const variant of def.variants ?? []) {
        if (variant.archive !== archive) view.clearDeck(variant.archive)
      }
      if (lastArchive != null) untrack(() => axis.setFrames(id, null))
      lastArchive = archive
    }
    if (!layers.isOn(path, id)) {
      token++
      for (const each of archivesOf(archive)) {
        if (wasOn) view.clearDeck(each)
        else view.setDeckHidden(each, true)
      }
      wasOn = false
      untrack(() => axis.setFrames(id, null))
      setStatus(id, '')
      return
    }
    wasOn = true
    for (const each of archivesOf(archive)) {
      view.setDeckSlot(each, deckSlot(id))
      view.setDeckHidden(each, false)
    }
    const clock = layerClock(def)
    if (!clock) {
      if (layerMeta.failed) setStatus(id, 'Unavailable')
      return
    }
    const { from, to } = axis.window
    const mine = ++token
    const index = (each: string): Promise<number[]> =>
      getWeatherFrames(each, from - clock.maxAgeMs, to).then((resp) =>
        [...resp.frames].sort((a, b) => a - b),
      )
    // A forecast that fails to load costs the forecast, not the layer.
    const ahead = forecast ? index(forecast).catch(() => [] as number[]) : Promise.resolve([])
    Promise.all([index(archive), ahead])
      .then(([observed, forecasted]) => {
        if (mine !== token) return
        const merged = mergeForecast(observed, forecasted)
        axis.setFrames(id, merged.frames, merged.forecastFrom)
        const total = merged.frames.length
        const count = `${total} frame${total === 1 ? '' : 's'} in window`
        const split = merged.forecastFrom
        const ahead = split == null ? 0 : merged.frames.filter((f) => f >= split).length
        setStatus(
          id,
          total ? (ahead ? `${count} · ${ahead} forecast` : count) : 'None in this window',
        )
      })
      .catch(() => {
        if (mine !== token) return
        axis.setFailed(id)
        setStatus(id, 'Unavailable')
      })
  })

  // The loaded neighborhood: a slice of the frame list around the playhead
  // (LOADED_FRAME_CAP) is all that exists as map sources, which bounds layer
  // count, warm fetch and GPU textures whatever the window. A new frame list
  // applies at once; a drifting playhead recenters on a throttle — a pending
  // timer isn't reset by further ticks, so playback and drag-scrubbing still
  // recenter every 150 ms instead of starving until the motion stops.
  let loaded: FrameRange = { start: 0, end: 0 }
  let loadedFrames: readonly number[] | undefined
  let center = 0
  let recenterTimer: ReturnType<typeof setTimeout> | null = null

  /** Split frames between the row's own deck and its forecast's. */
  const byArchive = (frames: readonly number[]): Map<string, number[]> => {
    const archive = layers.archiveOf(id)
    const split = new Map<string, number[]>(archivesOf(archive).map((each) => [each, []]))
    for (const frame of frames) split.get(axis.archiveOfFrame(def, frame))?.push(frame)
    return split
  }

  const applyNeighborhood = (view: View, frames: readonly number[]): void => {
    loaded = sliceRange(frames.length, center, LOADED_FRAME_CAP)
    loadedFrames = frames
    for (const [each, part] of byArchive(frames.slice(loaded.start, loaded.end))) {
      view.setDeckFrames(each, part)
    }
  }

  $effect(() => {
    const view = getView()
    if (!view || !layers.isOn(path, id)) return
    const archive = layers.archiveOf(id)
    const frames = axis.framesOf(id)
    if (!frames) return
    const frame = axis.frameFor(def)
    center = nearestIndex(frames, frame ?? axis.instant)
    if (frames !== loadedFrames) {
      applyNeighborhood(view, frames)
    } else if (
      needsRecenter(loaded, frames.length, center, RECENTER_MARGIN) &&
      recenterTimer == null
    ) {
      recenterTimer = setTimeout(() => {
        recenterTimer = null
        const now = getView()
        const list = untrack(() => axis.framesOf(id))
        if (now && list) applyNeighborhood(now, list)
      }, RECENTER_THROTTLE_MS)
    }
    // A gap resolves to null: the deck hides every frame rather than holding
    // a stale one. Of a merged row's two decks only the frame's owner shows.
    const owner = frame == null ? null : axis.archiveOfFrame(def, frame)
    for (const each of archivesOf(archive)) view.showDeckFrame(each, each === owner ? frame : null)
    if (axis.playhead.playing && frame != null && frames.length) {
      const next = Array.from(
        { length: Math.min(PLAYBACK_LOOKAHEAD, frames.length - 1) },
        (_, k) => frames[(center + 1 + k) % frames.length],
      )
      for (const [each, part] of byArchive(next)) if (part.length) view.primeDeckFrames(each, part)
    }
  })

  $effect(() => {
    const view = getView()
    const opacity = layers.opacityOf(id)
    for (const each of archivesOf(layers.archiveOf(id))) view?.setDeckOpacity(each, opacity)
  })

  $effect(() => () => {
    if (recenterTimer) clearTimeout(recenterTimer)
  })
}

/**
 * Run the view's clock: while playing, move the playhead one lead-layer frame
 * per dwell — but only once every enabled deck's last requested frame has
 * rendered, so the speed is a *minimum* dwell.
 *
 * @param getView Reactive getter for the engine façade.
 * @param path The routed map view.
 * @param axis The view's time axis.
 */
function mountClock(getView: () => View | undefined, path: MapViewPath, axis: TimeAxis): void {
  // Playback mode: swaps prefer the drain signal and the idle warm yields to
  // the lookahead priming (map.ts setDeckPlayback).
  $effect(() => {
    getView()?.setDeckPlayback(axis.playhead.playing)
  })

  $effect(() => {
    if (!axis.playhead.playing) return
    const timer = setInterval(() => {
      const view = getView()
      if (!view || view.deckSwapPending()) return
      const next = axis.nextInstant(path)
      if (next == null) axis.playhead.playing = false
      else axis.playhead.seek(next)
    }, axis.playhead.speed.dwellMs)
    return () => clearInterval(timer)
  })

  // With no frame layer on there is nothing to scrub: the playhead returns
  // to the window's end.
  $effect(() => {
    if (!axis.frameLayers(path).length) untrack(() => axis.playhead.park())
  })

  // Leaving the view pauses; the scrubbed instant is kept for the return.
  $effect(() => () => {
    axis.playhead.playing = false
  })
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

  const axis = axisFor(path)
  layerMeta.load()
  for (const def of LAYERS) if (isFrameLayer(def)) mountFrameLayer(getView, path, axis, def)
  mountClock(getView, path, axis)

  // Tap-for-value: while a value-index layer is on (its served entry carries
  // a scale), a tap on bare map reads the number behind the pixel — from the
  // frame on screen, so the popup always agrees with the picture.
  let tapToken = 0
  $effect(() => {
    const view = getView()
    if (!view) return
    const valued = LAYERS.filter(
      (l) =>
        isFrameLayer(l) &&
        layers.isOn(path, l.id) &&
        layerMeta.rasterOf(layers.archiveOf(l.id))?.scale != null,
    )
    if (!valued.length) return
    // Tracked on purpose: when a value layer's frame changes, this effect
    // re-runs and its cleanup closes a reading taken from the old frame.
    for (const def of valued) axis.frameFor(def)
    const onTap = (at: { lat: number; lon: number }): void => {
      const reads = valued.flatMap((def) => {
        const frame = axis.frameFor(def)
        return frame == null ? [] : [{ def, frame, archive: axis.archiveOfFrame(def, frame) }]
      })
      if (!reads.length) return
      const mine = ++tapToken
      Promise.all(
        reads.map(async (r) => {
          const got = await getWeatherValue(r.archive, r.frame, at.lat, at.lon)
          const label = axis.isForecast(r.def, r.frame) ? `${r.def.label} forecast` : r.def.label
          return { label, frame: r.frame, value: got.value, unit: got.unit }
        }),
      )
        .then((readings) => {
          if (mine === tapToken) view.showInfoPopup(at, valuePopupHtml(readings))
        })
        .catch(() => {
          /* a failed read shows nothing — the layer row already says "Unavailable" */
        })
    }
    view.onTap(onTap)
    return () => {
      tapToken++
      view.offTap(onTap)
      view.hideInfoPopup()
    }
  })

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

  // Borders are lines of the basemap archive; the row only gates their visibility.
  $effect(() => {
    getView()?.setBordersVisible(layers.isOn(path, 'borders'))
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

  // Watches & warnings. Live, it is the latest snapshot, re-read on the
  // fetcher's tick so a long session drops expired polygons. Off live (a past
  // window or a scrubbed playhead) that snapshot would be wrong: the window's
  // alert history is fetched once and the playhead filters it per instant, so
  // playback never waits on a request.
  let alertHistory = $state.raw<Feature[] | null>(null)
  let paintedKey: string | null = null

  $effect(() => {
    const view = getView()
    if (!view) return
    if (!layers.isOn(path, 'warnings')) {
      clearWarnings(view)
      setStatus('warnings', '')
      alertHistory = null
      paintedKey = null
      return
    }
    if (!axis.live) {
      // Entering history mode: now's polygons come down before the past's
      // arrive. A refetch of the same mode (a live window's tick under a
      // scrubbed playhead) keeps what is painted.
      if (untrack(() => alertHistory) == null) {
        clearWarnings(view)
        paintedKey = null
      }
      const { from, to } = axis.window
      loadWarningHistory(from, to)
        .then((data) => {
          if (!data) return
          alertHistory = data.features
          if (data.fetched_at == null) setStatus('warnings', 'No alert history captured yet')
        })
        .catch(() => {
          alertHistory = null
          setStatus('warnings', 'Unavailable')
        })
      return
    }
    alertHistory = null
    paintedKey = null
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

  // The history's alerts at the playhead. Repaints only when the active set
  // changes, not on every playhead tick.
  $effect(() => {
    const view = getView()
    const history = alertHistory
    if (!view || !history || axis.live || !layers.isOn(path, 'warnings')) return
    const active = alertsAt(history, axis.instant)
    const key = alertSetKey(active)
    if (key !== paintedKey) {
      view.setWarnings({ type: 'FeatureCollection', features: active })
      paintedKey = key
    }
    if (history.length) setStatus('warnings', `${active.length} of ${history.length} in window`)
  })
}
