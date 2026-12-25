/**
 * Borders-overlay unit tests — the layer specs the engine installs.
 */

import { describe, expect, it } from 'vitest'

import { BASEMAP_SOURCE, BORDER_LAYER_IDS, borderLayers, BORDERS_SOURCE_SPEC } from './borders'

describe('borderLayers', () => {
  it('builds the casing under the core, both from the boundaries source layer', () => {
    const built = borderLayers(BASEMAP_SOURCE, 'dark', true)
    expect(built.map((l) => l.id)).toEqual([...BORDER_LAYER_IDS])
    for (const layer of built) {
      expect(layer.source).toBe(BASEMAP_SOURCE)
      expect(layer['source-layer']).toBe('boundaries')
    }
  })

  it('keeps country and state lines only', () => {
    const [casing] = borderLayers(BASEMAP_SOURCE, 'dark', true)
    expect(casing.filter).toEqual(['match', ['get', 'kind'], ['country', 'region'], true, false])
  })

  it('starts hidden or visible as asked', () => {
    for (const layer of borderLayers(BASEMAP_SOURCE, 'dark', false)) {
      expect(layer.layout?.visibility).toBe('none')
    }
    for (const layer of borderLayers(BASEMAP_SOURCE, 'dark', true)) {
      expect(layer.layout?.visibility).toBe('visible')
    }
  })

  it('flips core and halo with the ground so the core contrasts bare basemap', () => {
    const [darkCasing, darkCore] = borderLayers(BASEMAP_SOURCE, 'dark', true)
    const [lightCasing, lightCore] = borderLayers(BASEMAP_SOURCE, 'light', true)
    expect(darkCore.paint?.['line-color']).not.toBe(lightCore.paint?.['line-color'])
    expect(darkCasing.paint?.['line-color']).not.toBe(darkCore.paint?.['line-color'])
    expect(lightCasing.paint?.['line-color']).not.toBe(lightCore.paint?.['line-color'])
  })
})

describe('BORDERS_SOURCE_SPEC', () => {
  it('caps the raster base’s own source below street zooms', () => {
    expect(BORDERS_SOURCE_SPEC.maxzoom).toBeLessThanOrEqual(8)
  })
})
