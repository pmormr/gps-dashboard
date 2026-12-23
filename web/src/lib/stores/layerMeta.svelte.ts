/**
 * Served layer metadata — the frame layers' time contracts, read once from
 * the backend registry (`/api/weather/layers`).
 *
 * The backend owns cadence and max age (plans/data-layers-plan.md T1); the
 * frontend keeps no copy, so a frame layer has no clock — and draws nothing —
 * until this store has loaded. A failed load retries on a timer: the same
 * server serves the frames, so there is nothing to show in the meantime.
 */

import { getWeatherLayers } from '../api'
import { clocksFrom, type LayerClock, type LayerId } from '../layerRegistry'

/** Delay before re-requesting the registry after a failed load. */
const RETRY_MS = 15_000

class LayerMetaStore {
  private clocks = $state<Record<string, LayerClock>>({})
  /** The last load failed (a retry is scheduled). */
  failed = $state(false)
  private started = false

  /** A frame layer's clock, or undefined until the registry has loaded. */
  clockOf(id: LayerId): LayerClock | undefined {
    return this.clocks[id]
  }

  /** Load the registry once; later calls are no-ops. */
  load(): void {
    if (this.started) return
    this.started = true
    this.request()
  }

  private request(): void {
    getWeatherLayers()
      .then((resp) => {
        this.clocks = clocksFrom(resp.layers)
        this.failed = false
      })
      .catch(() => {
        this.failed = true
        setTimeout(() => this.request(), RETRY_MS)
      })
  }
}

/** The app-wide layer metadata. */
export const layerMeta = new LayerMetaStore()
