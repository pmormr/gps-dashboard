/**
 * Layer-registry unit tests — the table's invariants and the pure set helpers
 * the store and panel build on.
 */

import { describe, expect, it } from 'vitest'

import {
  archiveFor,
  clocksFrom,
  deckSlot,
  defaultEnabled,
  groupedLayersFor,
  isFrameLayer,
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

  it('marks the raster weather layers as the frame layers', () => {
    expect(LAYERS.filter(isFrameLayer).map((l) => l.id)).toEqual(['radar', 'rain', 'temp', 'snow'])
  })

  it('stacks snow under rain under radar', () => {
    expect(deckSlot('snow')).toBeLessThan(deckSlot('rain'))
    expect(deckSlot('rain')).toBeLessThan(deckSlot('temp'))
    expect(deckSlot('temp')).toBeLessThan(deckSlot('radar'))
  })

  it('draws a layer with variants from the chosen one, the first by default', () => {
    const rain = layerDef('rain')
    expect(archiveFor(rain)).toBe('rain_24h')
    expect(archiveFor(rain, '72h')).toBe('rain_72h')
    expect(archiveFor(rain, 'nope')).toBe('rain_24h')
    expect(archiveFor(layerDef('radar'), '72h')).toBe('radar')
  })

  it('reads clocks off the served raster entries only', () => {
    const raster = {
      id: 'radar',
      kind: 'raster' as const,
      label: 'Radar',
      attribution: 'NOAA',
      cadence_ms: 420_000,
      max_age_ms: 900_000,
      retention_ms: 1,
      min_zoom: 2,
      max_zoom: 8,
      bounds: [-126, 24, -66, 49] as [number, number, number, number],
      encoding: 'color' as const,
      scale: null,
      legend: [],
      frames: { count: 0, oldest: null, newest: null },
    }
    const vector = {
      id: 'warnings',
      kind: 'vector' as const,
      label: 'Watches & warnings',
      attribution: 'NOAA',
      history_ms: 1,
    }
    expect(clocksFrom([raster, vector])).toEqual({
      radar: { cadenceMs: 420_000, maxAgeMs: 900_000 },
    })
  })

  it('looks a layer up by id', () => {
    expect(layerDef('radar').group).toBe('weather')
  })
})

describe('per-view sets', () => {
  it('starts Map on the track and its stops', () => {
    expect([...defaultEnabled('/map')].sort()).toEqual(['stops', 'track'])
  })

  it('starts Weather on radar, warnings and the borders that read over them', () => {
    expect([...defaultEnabled('/weather')].sort()).toEqual(['borders', 'radar', 'warnings'])
  })

  it('offers the borders on Map, off until asked for', () => {
    expect(layersFor('/map').map((l) => l.id)).toContain('borders')
    expect(defaultEnabled('/map').has('borders')).toBe(false)
  })

  it('offers the weather layers on Map, off until asked for', () => {
    const map = layersFor('/map').map((l) => l.id)
    expect(map).toContain('warnings')
    expect(map).toContain('radar')
    expect(defaultEnabled('/map').has('radar')).toBe(false)
    expect(layersFor('/weather').map((l) => l.id)).toEqual([
      'radar',
      'rain',
      'temp',
      'snow',
      'warnings',
      'borders',
    ])
  })

  it('groups a view’s layers in section order, dropping empty sections', () => {
    expect(groupedLayersFor('/map').map((g) => g.key)).toEqual([
      'van',
      'history',
      'places',
      'weather',
      'reference',
    ])
    expect(groupedLayersFor('/weather').map((g) => g.key)).toEqual(['weather', 'reference'])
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
