/**
 * Camera-memory unit tests — the save/enter policy behind per-view cameras.
 */

import { describe, expect, it } from 'vitest'

import { CameraMemory, CONUS_BOX, type Pose, remembersCamera } from './cameraMemory'

const BOULDER: Pose = { lat: 40, lon: -105.3, bearing: 30, pitch: 0, zoom: 11 }

describe('first visit', () => {
  it('fits Weather to the lower 48', () => {
    expect(new CameraMemory().enter('/weather', false)).toEqual({ kind: 'fit', box: CONUS_BOX })
  })

  it('leaves Map to its own trail fit', () => {
    expect(new CameraMemory().enter('/map', false)).toEqual({ kind: 'keep' })
  })
})

describe('round trip', () => {
  it('restores each view’s own pose', () => {
    const mem = new CameraMemory()
    const national: Pose = { lat: 38, lon: -96, bearing: 0, pitch: 0, zoom: 4 }
    mem.save('/map', BOULDER, false)
    mem.save('/weather', national, false)
    expect(mem.enter('/map', false)).toEqual({ kind: 'restore', pose: BOULDER })
    expect(mem.enter('/weather', false)).toEqual({ kind: 'restore', pose: national })
  })

  it('ignores a save before the engine exists', () => {
    const mem = new CameraMemory()
    mem.save('/map', null, false)
    expect(mem.enter('/map', false)).toEqual({ kind: 'keep' })
  })
})

describe('Drive', () => {
  it('neither saves nor restores — the follow loop owns the camera', () => {
    const mem = new CameraMemory()
    expect(remembersCamera('/drive')).toBe(false)
    mem.save('/drive', BOULDER, false)
    expect(mem.enter('/drive', false)).toEqual({ kind: 'keep' })
  })
})

describe('3D toggled while away', () => {
  it('flattens a tilted pose when terrain was turned off', () => {
    const mem = new CameraMemory()
    mem.save('/map', { ...BOULDER, pitch: 60 }, true)
    expect(mem.enter('/map', false)).toEqual({
      kind: 'restore',
      pose: { ...BOULDER, pitch: 0, bearing: 0 },
    })
  })

  it('tilts a flat pose when terrain was turned on, keeping its bearing', () => {
    const mem = new CameraMemory()
    mem.save('/map', BOULDER, false)
    expect(mem.enter('/map', true)).toEqual({ kind: 'restore', pose: { ...BOULDER, pitch: 60 } })
  })
})
