/**
 * Layer-registry unit tests — the table's invariants and the pure set helpers
 * the store and panel build on.
 */

import { describe, expect, it } from 'vitest'

import {
  defaultEnabled,
  groupedLayersFor,
  LAYER_GROUPS,
  LAYERS,
  layerDef,
  layerSetView,
  layersFor,
  withLayer,
} from './layerRegistry'

describe('registry table', () => {
  it('has unique ids', () => {
    const ids = LAYERS.map((l) => l.id)
    expect(new Set(ids).size).toBe(ids.length)
  })

  it('only defaults a layer on where the view offers it', () => {
    for (const layer of LAYERS) {
      for (const view of layer.defaultOn) expect(layer.views).toContain(view)
    }
  })

  it('files every layer under a known group', () => {
    const groups = new Set(LAYER_GROUPS.map((g) => g.key))
    for (const layer of LAYERS) expect(groups.has(layer.group)).toBe(true)
  })

  it('offers no layer on Drive — Drive has no panel', () => {
    expect(layersFor('/drive')).toEqual([])
  })

  it('gives a clock to exactly the frame layers', () => {
    for (const layer of LAYERS) expect(layer.clock != null).toBe(layer.time === 'frame')
  })

  it('looks a layer up by id', () => {
    expect(layerDef('radar').group).toBe('weather')
  })
})

describe('per-view sets', () => {
  it('starts Map on the track and its stops', () => {
    expect([...defaultEnabled('/map')].sort()).toEqual(['stops', 'track'])
  })

  it('starts Weather on radar and warnings', () => {
    expect([...defaultEnabled('/weather')].sort()).toEqual(['radar', 'warnings'])
  })

  it('offers the weather layers on Map, off until asked for', () => {
    const map = layersFor('/map').map((l) => l.id)
    expect(map).toContain('warnings')
    expect(map).toContain('radar')
    expect(defaultEnabled('/map').has('radar')).toBe(false)
    expect(layersFor('/weather').map((l) => l.id)).toEqual(['radar', 'warnings'])
  })

  it('groups a view’s layers in section order, dropping empty sections', () => {
    expect(groupedLayersFor('/map').map((g) => g.key)).toEqual([
      'van',
      'history',
      'places',
      'weather',
    ])
    expect(groupedLayersFor('/weather').map((g) => g.key)).toEqual(['weather'])
  })

  it('resolves Drive to Map’s set', () => {
    expect(layerSetView('/drive')).toBe('/map')
    expect(layerSetView('/weather')).toBe('/weather')
  })
})

describe('withLayer', () => {
  it('returns a new set with the layer switched', () => {
    const before = defaultEnabled('/map')
    const after = withLayer(before, '/map', 'phone', true)
    expect(after.has('phone')).toBe(true)
    expect(before.has('phone')).toBe(false)
    expect(withLayer(after, '/map', 'phone', false).has('phone')).toBe(false)
  })

  it('ignores a layer the view does not offer', () => {
    expect(withLayer(new Set(), '/weather', 'phone', true).has('phone')).toBe(false)
  })
})
