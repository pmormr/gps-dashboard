/**
 * Borders overlay — country and state lines drawn *above* the weather frames.
 *
 * The basemap's own boundary lines are hairlines that sit in the line stack
 * under every raster deck, so a weather layer hides them. This overlay redraws
 * the same `boundaries` features from the basemap archive as a cased line (a
 * core over a contrasting halo), which reads on bare ground and on any palette
 * color alike.
 *
 * Pure: builds layer specs only, so the engine (`map.ts`) owns the GL calls
 * and this stays testable without MapLibre.
 */

import type {
  ExpressionSpecification,
  LineLayerSpecification,
  VectorSourceSpecification,
} from 'maplibre-gl'

import type { MapGround } from './mapPrefs'

/** The vector basemap style's own source, reused when the style carries it. */
export const BASEMAP_SOURCE = 'protomaps'

/** The overlay's own source id on a style without the basemap source (raster). */
export const BORDERS_SOURCE = 'borders-osm'

/** Layer ids, bottom to top. */
export const BORDER_LAYER_IDS = ['borders-casing', 'borders-line'] as const

/**
 * The overlay's own source for a raster base. Capped low: the archive's tiles
 * carry every basemap layer, and a border overzooms cleanly, so street-zoom
 * tiles are never fetched for one line.
 */
export const BORDERS_SOURCE_SPEC: VectorSourceSpecification = {
  type: 'vector',
  url: 'pmtiles:///tiles/osm.pmtiles',
  maxzoom: 7,
}

const IS_COUNTRY: ExpressionSpecification = ['==', ['get', 'kind'], 'country']

/** Country and state/province lines only — counties and localities stay out. */
const BORDER_FILTER: ExpressionSpecification = [
  'match',
  ['get', 'kind'],
  ['country', 'region'],
  true,
  false,
]

/** A zoom-interpolated width, country lines heavier than state lines. */
function widthBy(
  stops: readonly { zoom: number; country: number; state: number }[],
): ExpressionSpecification {
  const pairs = stops.flatMap((s) => [s.zoom, ['case', IS_COUNTRY, s.country, s.state]])
  return ['interpolate', ['linear'], ['zoom'], ...pairs] as unknown as ExpressionSpecification
}

const CORE_WIDTH = widthBy([
  { zoom: 3, country: 1.4, state: 0.9 },
  { zoom: 6, country: 2.2, state: 1.5 },
  { zoom: 10, country: 3, state: 2.2 },
])

const CASING_WIDTH = widthBy([
  { zoom: 3, country: 3.2, state: 2.4 },
  { zoom: 6, country: 4.6, state: 3.6 },
  { zoom: 10, country: 6, state: 4.8 },
])

/** Core and halo colors per ground: the core contrasts the bare basemap. */
const COLORS: Readonly<Record<MapGround, { core: string; casing: string }>> = {
  dark: { core: '#f8fafc', casing: '#020617' },
  light: { core: '#0f172a', casing: '#ffffff' },
}

/**
 * The overlay's layers, bottom to top.
 *
 * @param source The style source carrying the `boundaries` source layer.
 * @param ground The basemap's ground tone.
 * @param visible Whether the layers start visible.
 */
export function borderLayers(
  source: string,
  ground: MapGround,
  visible: boolean,
): LineLayerSpecification[] {
  const { core, casing } = COLORS[ground]
  const layout: LineLayerSpecification['layout'] = {
    'line-join': 'round',
    'line-cap': 'round',
    visibility: visible ? 'visible' : 'none',
  }
  const base = { type: 'line', source, 'source-layer': 'boundaries', filter: BORDER_FILTER } as const
  return [
    {
      ...base,
      id: BORDER_LAYER_IDS[0],
      layout,
      paint: { 'line-color': casing, 'line-width': CASING_WIDTH, 'line-opacity': 0.55 },
    },
    {
      ...base,
      id: BORDER_LAYER_IDS[1],
      layout,
      paint: { 'line-color': core, 'line-width': CORE_WIDTH },
    },
  ]
}
