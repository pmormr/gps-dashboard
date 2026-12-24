import type { Component } from 'svelte'

import type { MapViewPath } from './layerRegistry'

import Places from '../views/Places.svelte'
import Broadcast from '../views/Broadcast.svelte'
import Cameras from '../views/Cameras.svelte'
import CamerasDrive from '../views/CamerasDrive.svelte'
import Data from '../views/Data.svelte'
import Diagnostics from '../views/Diagnostics.svelte'
import Docs from '../views/Docs.svelte'
import Drive from '../views/Drive.svelte'
import Fridge from '../views/Fridge.svelte'
import Globe from '../views/Globe.svelte'
import Gpsd from '../views/Gpsd.svelte'
import Home from '../views/Home.svelte'
import Map from '../views/Map.svelte'
import Mediamtx from '../views/Mediamtx.svelte'
import NotFound from '../views/NotFound.svelte'
import Ntp from '../views/Ntp.svelte'
import Radio from '../views/Radio.svelte'
import Sensors from '../views/Sensors.svelte'
import Skyplot from '../views/Skyplot.svelte'
import Sky from '../views/Sky.svelte'
import Syslog from '../views/Syslog.svelte'
import Systems from '../views/Systems.svelte'
import Trends from '../views/Trends.svelte'
import Weather from '../views/Weather.svelte'

/** A client-side route: a path, the view it renders, and the NAV tab it lives under. */
export interface RouteDef {
  path: string
  component: Component
  /** The top-level NAV `to` this route highlights (a sub-route lights its parent). */
  tab: string
  /** Match `path` and any `path/...` sub-path (e.g. `/docs/devices/pmpi1.md`). */
  prefix?: boolean
}

/** Routes the SPA owns and renders client-side. Every top-level destination + drill-in. */
export const routes: RouteDef[] = [
  { path: '/', component: Home, tab: '/' },
  { path: '/map', component: Map, tab: '/map' },
  { path: '/drive', component: Drive, tab: '/drive' },
  { path: '/places', component: Places, tab: '/places' },
  { path: '/systems', component: Systems, tab: '/systems' },
  { path: '/diagnostics', component: Diagnostics, tab: '/diagnostics' },
  { path: '/docs', component: Docs, tab: '/docs', prefix: true },
  { path: '/sky', component: Sky, tab: '/sky' },
  { path: '/passes', component: Sky, tab: '/sky' },
  { path: '/globe', component: Globe, tab: '/sky' },
  { path: '/skyplot', component: Skyplot, tab: '/sky' },
  { path: '/ntp', component: Ntp, tab: '/diagnostics' },
  { path: '/gpsd', component: Gpsd, tab: '/diagnostics' },
  { path: '/syslog', component: Syslog, tab: '/diagnostics' },
  { path: '/mediamtx', component: Mediamtx, tab: '/diagnostics' },
  { path: '/data', component: Data, tab: '/diagnostics' },
  { path: '/sensors', component: Sensors, tab: '/systems' },
  { path: '/trends', component: Trends, tab: '/trends' },
  { path: '/fridge', component: Fridge, tab: '/systems' },
  { path: '/radio', component: Radio, tab: '/radio' },
  { path: '/weather', component: Weather, tab: '/weather' },
  { path: '/cameras', component: Cameras, tab: '/cameras' },
  { path: '/cameras/drive', component: CamerasDrive, tab: '/cameras' },
  { path: '/broadcast', component: Broadcast, tab: '/broadcast' },
]

/** Fallback view for an unmatched client path. */
export const notFoundRoute: RouteDef = { path: '*', component: NotFound, tab: '' }

/** A top-level navigation destination — a client-side SPA route. */
export interface NavItem {
  label: string
  icon: string
  to: string
}

export const NAV: NavItem[] = [
  { label: 'Home', icon: '◉', to: '/' },
  { label: 'Map', icon: '🗺️', to: '/map' },
  { label: 'Drive', icon: '🧭', to: '/drive' },
  { label: 'Places', icon: '🏞️', to: '/places' },
  { label: 'Systems', icon: '🔋', to: '/systems' },
  { label: 'Diagnostics', icon: '🩺', to: '/diagnostics' },
  { label: 'Trends', icon: '📈', to: '/trends' },
  { label: 'Docs', icon: '📓', to: '/docs' },
  { label: 'Sky', icon: '🛰️', to: '/sky' },
  { label: 'Radio', icon: '📻', to: '/radio' },
  { label: 'Weather', icon: '🌦️', to: '/weather' },
  { label: 'Cameras', icon: '📷', to: '/cameras' },
  { label: 'Broadcast', icon: '📡', to: '/broadcast' },
]

/**
 * Tabs kept on the phone bottom bar; everything else in NAV folds into a "More"
 * sheet (the desktop sidebar always shows all of NAV). Twelve tabs crush a phone
 * bar — five + More keeps the primary destinations one tap away.
 */
export const PHONE_PRIMARY_TABS: string[] = ['/', '/map', '/drive', '/places', '/radio']

/** One link in a section's secondary nav (the sticky pill strip). */
export interface SectionLink {
  label: string
  to: string
}

/**
 * Secondary-nav destinations for a top-level tab, keyed by that tab's `to`.
 * `Shell` renders the pill strip for whichever section owns the current route
 * (`router.current.tab`), so a sub-view needs no per-view wiring. The one shared
 * treatment that replaced the ad-hoc Systems button list + Sky `.views` strip.
 */
export const SECTIONS: Record<string, SectionLink[]> = {
  '/cameras': [
    { label: 'Grid', to: '/cameras' },
    { label: 'Driving', to: '/cameras/drive' },
  ],
  '/systems': [
    { label: 'Overview', to: '/systems' },
    { label: 'Sensors', to: '/sensors' },
    { label: 'Trends', to: '/trends' },
    { label: 'Fridge', to: '/fridge' },
  ],
  '/diagnostics': [
    { label: 'Overview', to: '/diagnostics' },
    { label: 'Time', to: '/ntp' },
    { label: 'GPS', to: '/gpsd' },
    { label: 'Logs', to: '/syslog' },
    { label: 'Media', to: '/mediamtx' },
    { label: 'Data', to: '/data' },
  ],
  '/sky': [
    { label: 'Passes', to: '/sky' },
    { label: 'Skyplot', to: '/skyplot' },
    { label: 'Globe', to: '/globe' },
  ],
}

/** One launcher tile on a section hub (the Systems landing grid). */
export interface HubTile {
  label: string
  to: string
  /** A live one-line status under the label (stream count, fix, temps). */
  sub?: string
  /** Liveness dot; omit for a static destination (e.g. Trends). */
  dot?: 'ok' | 'warn' | 'err'
}

/** A panel on the map's right icon rail. */
export type RailPanel = 'data' | 'style' | 'inspect' | 'drive'

/** Rail button chrome per panel, in rail order. */
export const RAIL_PANELS: Record<RailPanel, { icon: string; label: string }> = {
  data: { icon: '🗂', label: 'Data layers' },
  style: { icon: '🎨', label: 'Map style' },
  inspect: { icon: '📊', label: 'Inspect window' },
  drive: { icon: '🧭', label: 'Drive HUD' },
}

/** The shell-rendered chrome a map route wants over the shared engine. */
export interface MapChromeDef {
  /** Rail panels, top to bottom; a one-entry list renders a single button. */
  rail: RailPanel[]
  /**
   * Mount the TimeDock as the map's bottom overlay: `gps` is the full dock on
   * the global window (density strip, bookmark/save); `clock` is the window
   * picker + playhead only, on the view's own window.
   */
  timeDock?: 'gps' | 'clock'
}

/**
 * Map chrome per route, keyed by route path. The engine and the `layers` /
 * `selection` stores are singletons, so the controls over them are shell-owned
 * (`App` renders `MapChrome` from this table) rather than re-declared by each
 * map view — engine-wide state gets shell chrome, view-local state stays in the
 * view. Drive keeps its rail short (HUD knobs + style): the column sits where
 * the town-compass marks along the top-right edge would go, and its layer set
 * is Map's (no Data layers button — .claude/modules/frontend.md L11).
 */
export const MAP_CHROME: Record<MapViewPath, MapChromeDef> = {
  '/map': { rail: ['data', 'style', 'inspect'], timeDock: 'gps' },
  '/drive': { rail: ['drive', 'style'] },
  '/weather': { rail: ['data', 'style'], timeDock: 'clock' },
}
