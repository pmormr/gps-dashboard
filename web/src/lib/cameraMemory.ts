/**
 * Per-view camera memory for the shared map engine.
 *
 * The engine is a keep-alive singleton, so without this every map view opens
 * on whatever camera the last one left. Each view that owns a camera has its
 * pose saved when it hides and restored when it shows; a first visit gets the
 * view's opening shot instead. Pure — `mapHost.ts` applies the result — so the
 * policy is testable without MapLibre.
 */

import type { MapViewPath } from './layerRegistry'

/** A camera pose (structurally the engine's `CameraPose`). */
export interface Pose {
  lat: number
  lon: number
  bearing: number
  pitch: number
  zoom: number
}

/** A `[west, south, east, north]` box in degrees. */
export type Box = readonly [number, number, number, number]

/** The lower 48, Weather's opening shot. */
export const CONUS_BOX: Box = [-125, 24.5, -66.5, 49.5]

/** What a view's entry should do to the camera. */
export type CameraEntry =
  | { kind: 'restore'; pose: Pose }
  | { kind: 'fit'; box: Box }
  | { kind: 'keep' }

/** A saved pose plus the 3D state it was saved under. */
interface Saved {
  pose: Pose
  terrain: boolean
}

/** Pitch the 3D toggle eases to when on (`setTerrainEnabled` in map.ts). */
const TERRAIN_PITCH = 60

/** Whether a view keeps its own camera. Drive's follow loop owns its pose. */
export function remembersCamera(view: MapViewPath): boolean {
  return view !== '/drive'
}

/** Saved cameras by view, with the entry policy. */
export class CameraMemory {
  private saved = new Map<MapViewPath, Saved>()

  /**
   * Record a view's pose as it hides.
   *
   * @param view The view being left.
   * @param pose Its camera right now; null (engine not initialised) is a no-op.
   * @param terrain Whether 3D terrain is on — pitch is only meaningful with it.
   */
  save(view: MapViewPath, pose: Pose | null, terrain: boolean): void {
    if (!pose || !remembersCamera(view)) return
    this.saved.set(view, { pose, terrain })
  }

  /**
   * Decide a view's camera as it shows.
   *
   * A saved pose is restored as left, unless the 3D toggle changed while the
   * view was away: then pitch and bearing follow the toggle's own rule (60°
   * and the saved bearing when on, flat north-up when off) rather than
   * replaying a tilt the current terrain state wouldn't produce. A first
   * visit fits Weather to the lower 48 and leaves the other views to their
   * own opening logic (Map's trail fit, Drive's follow).
   *
   * @param view The view being shown.
   * @param terrain Whether 3D terrain is on now.
   * @returns The camera action to apply.
   */
  enter(view: MapViewPath, terrain: boolean): CameraEntry {
    if (!remembersCamera(view)) return { kind: 'keep' }
    const hit = this.saved.get(view)
    if (!hit) return view === '/weather' ? { kind: 'fit', box: CONUS_BOX } : { kind: 'keep' }
    if (hit.terrain === terrain) return { kind: 'restore', pose: hit.pose }
    return {
      kind: 'restore',
      pose: {
        ...hit.pose,
        pitch: terrain ? TERRAIN_PITCH : 0,
        bearing: terrain ? hit.pose.bearing : 0,
      },
    }
  }
}
