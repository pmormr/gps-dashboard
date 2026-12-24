// Typed client for the Van OS JSON API. One function per endpoint; shapes mirror
// the Flask routes (api/routes/*). Same-origin in production; proxied to Flask in dev.

import type { FeatureCollection } from 'geojson'

import type { BroadcastFeeds, BroadcastLogs, BroadcastStatus } from './broadcast'
import type { DocsTree } from './docs'
import type { TrackGap, TrackPoint } from './geo'
import type { DroneFlight } from './map'

export interface LocationReading {
  timestamp: string
  lat: number
  lon: number
  speed: number | null
  altitude: number | null
  track: number | null
  mode: number | null
}

export interface GnssReading {
  timestamp: string
  nsat_used: number | null
  nsat_seen: number | null
  hdop: number | null
  vdop: number | null
  pdop: number | null
}

export interface HouseReading {
  timestamp: string
  battery_soc: number | null
  battery_voltage: number | null
  battery_current: number | null
  battery_power: number | null
  battery_state: number | null
  time_to_go_s: number | null
  pv_power: number | null
  pv_yield_today_kwh: number | null
  solar_state: number | null
  dc_system_power: number | null
  ac_consumption_power: number | null
}

export interface CabinReading {
  timestamp: string
  temp_c: number | null
  humidity_pct: number | null
  dew_point_c: number | null
  pressure_hpa: number | null
  iaq: number | null
  co2_equivalent: number | null
}

export interface VanReading {
  timestamp: string
  rpm: number | null
  speed_kph: number | null
  coolant_c: number | null
  engine_load_pct: number | null
  fuel_level_pct: number | null
  voltage_v: number | null
  ambient_air_c: number | null
  /** Derived server-side at read time (speed density, common/obd.py). */
  fuel_rate_lph: number | null
  /** Derived server-side from fuel_rate_lph at a constant BSFC (common/obd.py). */
  power_kw: number | null
}

export interface PiReading {
  timestamp: string
  cpu_temp_c: number | null
  load_1m: number | null
  mem_used_pct: number | null
  disk_root_pct: number | null
  disk_nvme_pct: number | null
  disk_nvme_free_gb: number | null
  uptime_s: number | null
  /** A live throttle condition right now (active undervolt/throttle), decoded
   * server-side from the vcgencmd bitmask's live bits; false = healthy. */
  throttled_now: boolean
}

export interface RouterReading {
  timestamp: string
  wan_up: number | null
  wan_ping_ms: number | null
  wan_rx_kbps: number | null
  wan_tx_kbps: number | null
  halow_rssi_dbm: number | null
  halow_stations: number | null
  halow_rx_mbps: number | null
  halow_tx_mbps: number | null
  halow_temp_c: number | null
  dhcp_leases: number | null
  uptime_s: number | null
}

export interface NvrReading {
  timestamp: string
  hdd_ok: number | null
  hdd_temp_c: number | null
  channels_video_loss: number | null
  cpu_pct: number | null
  mem_used_pct: number | null
  clock_offset_s: number | null
}

/** Camera-fleet aggregate — Home never shows per-camera detail. */
export interface CamerasAggregate {
  /** Oldest of the per-camera latest readings — stale if any camera stream stops. */
  timestamp: string
  online: number
  total: number
}

export interface ServiceState {
  name: string
  state: string
}

/** Decode metadata (a METRIC_META slice) for an enum column /api/status serves raw —
 * fed to lib/sensors.decodeCoded so Home decodes from the shared schema. */
export interface StatusMeta {
  codec: string
  codes: Record<string, string>
}

/** The /api/status Home aggregate; any domain is null when it has no readings yet. */
export interface Status {
  now: string
  location: LocationReading | null
  gnss: GnssReading | null
  /** GNSS receiver-chain health: ok / no_signal (receiver up, no satellite signal —
   * antenna path) / no_fix (some signal, no solution) / offline (logger silent);
   * null when the logger has never written. */
  gnss_link: string | null
  house: HouseReading | null
  cabin: CabinReading | null
  van: VanReading | null
  /** OBD stream health from the sensors registry: online / no_adapter / no_car /
   * offline (reader down) / unknown; null when the stream never registered. */
  obd_link: string | null
  pi: PiReading | null
  router: RouterReading | null
  nvr: NvrReading | null
  cameras: CamerasAggregate | null
  /** codec+codes for the enum columns Home decodes via decodeCoded (battery/solar state). */
  meta: { battery_state: StatusMeta; solar_state: StatusMeta }
  services: ServiceState[]
  ntp: { synced: boolean | null } | null
}

async function getJSON<T>(url: string, signal?: AbortSignal): Promise<T> {
  const resp = await fetch(url, { signal })
  if (!resp.ok) throw new Error(`${url} → ${resp.status}`)
  return resp.json() as Promise<T>
}

/**
 * Build a query string, skipping null / undefined / '' values and stringifying
 * the rest. Callers do their own array joins, key renames, and value transforms
 * before handing the value in.
 */
function qs(params: Record<string, string | number | boolean | null | undefined>): string {
  const sp = new URLSearchParams()
  for (const [k, v] of Object.entries(params)) {
    if (v != null && v !== '') sp.set(k, String(v))
  }
  return sp.toString()
}

/** Fetch the Home status aggregate. */
export function getStatus(): Promise<Status> {
  return getJSON<Status>('/api/status')
}

/** A PASS/FAIL diagnostic check, shared by the NTP and gpsd status views. */
export interface StatusCheck {
  name: string
  ok: boolean
}

export interface NtpTracking {
  reference: string | null
  synced: boolean
  stratum: number | null
  offset_ms: number | null
  offset_dir: string | null
  rms_ms: number | null
  leap_status: string | null
}

export interface NtpSource {
  type: string
  selected: boolean
  name: string
  stratum: number
  sample: string
}

export interface NtpStatus {
  overall_ok: boolean
  checks: StatusCheck[]
  service_state: string
  tracking: NtpTracking
  sources: NtpSource[]
  gps_source: NtpSource | null
  pps_source: NtpSource | null
  pps_mode: boolean
  serving: boolean
  conflicts: string[]
}

/** Fetch NTP/chrony status. */
export function getNtp(): Promise<NtpStatus> {
  return getJSON<NtpStatus>('/api/ntp')
}

/** syslog-ng buffer counters; any field is null when stats aren't readable. */
export interface SyslogStats {
  /** Messages held in the on-disk buffer (0 = drained/online; >0 = buffering off-grid). */
  queued: number | null
  /** Messages lost to a buffer overflow — should always be 0. */
  dropped: number | null
  /** Total messages delivered to Graylog. */
  written: number | null
  /** Forward throughput over the last hour (events/sec). */
  eps_1h: number | null
  /** Messages relayed from other van devices (source s_net). */
  relayed: number | null
  /** This Pi's own messages (source s_src). */
  local: number | null
}

export interface SyslogStatus {
  overall_ok: boolean
  checks: StatusCheck[]
  service_state: string
  listening: { udp: boolean; tcp: boolean }
  destination: string
  stats: SyslogStats | null
}

/** Fetch the syslog-ng relay + Graylog forward/buffer status. */
export function getSyslog(): Promise<SyslogStatus> {
  return getJSON<SyslogStatus>('/api/syslog')
}

/** One MediaMTX hub path (stream): live state, codecs, and viewer count. */
export interface MediamtxPath {
  name: string
  /** True when the source is connected/publishing (on-demand cams are false when idle). */
  ready: boolean
  /** Source type string (e.g. rtspSource, rtspSession, publisher), or null. */
  source: string | null
  /** Codec labels of the live tracks (empty when idle). */
  tracks: string[]
  /** Number of clients currently reading this path. */
  readers: number
  bytes_received: number
  bytes_sent: number
}

export interface MediamtxStatus {
  overall_ok: boolean
  checks: StatusCheck[]
  service_state: string
  api_ok: boolean
  listening: { rtsp: boolean; webrtc: boolean }
  summary: { total: number; ready: number; readers: number }
  paths: MediamtxPath[]
}

/** Fetch the MediaMTX media-hub status. */
export function getMediamtx(): Promise<MediamtxStatus> {
  return getJSON<MediamtxStatus>('/api/mediamtx')
}

export interface GpsdLatest {
  timestamp: string
  lat: number
  lon: number
  speed: number | null
  altitude: number | null
}

export interface GpsdStatus {
  overall_ok: boolean
  checks: StatusCheck[]
  service_state: string
  device: string
  device_present: boolean
  fix_mode: number
  fix_label: string
  sats_used: number
  sats_visible: number
  latest: GpsdLatest | null
  data_age: number | null
  frozen: boolean
}

/** Fetch gpsd/receiver status. */
export function getGpsdStatus(): Promise<GpsdStatus> {
  return getJSON<GpsdStatus>('/api/gpsd/status')
}

/** One live fix from `/api/gpsd/live` — the Drive view's 1 Hz poll payload. */
export interface LiveFix {
  connected: boolean
  mode: number
  fix_label: string
  lat: number | null
  lon: number | null
  /** Doppler ground speed, m/s. */
  speed: number | null
  /** Course over ground, degrees true — noise below ~1 m/s (heading gate). */
  track: number | null
  /** Altitude (MSL preferred), metres. */
  alt: number | null
  /** Vertical speed, m/s. */
  climb: number | null
  time: string | null
  /** Fix age computed server-side, seconds — no client/Pi clock agreement needed. */
  fix_age_s: number | null
}

/** Fetch the freshest gpsd fix (TPV-only snapshot; Drive's live feed). */
export function getGpsdLive(): Promise<LiveFix> {
  return getJSON<LiveFix>('/api/gpsd/live')
}

/** One raw-tier trailing-window point (`/api/points/recent`, Drive breadcrumb seed). */
export interface RecentPoint {
  timestamp: string
  lat: number
  lon: number
}

export interface RecentPointsResponse {
  points: RecentPoint[]
  count: number
  raw_count: number
  minutes: number
}

/** Fetch the raw trailing window, stride-decimated (Drive breadcrumb seed). */
export function getPointsRecent(minutes: number, limit: number): Promise<RecentPointsResponse> {
  return getJSON<RecentPointsResponse>(`/api/points/recent?minutes=${minutes}&limit=${limit}`)
}

/** One mean-altitude bucket from /api/points/elevation. */
export interface ElevationBucket {
  timestamp: string
  /** Mean altitude over the bucket, metres. */
  altitude: number
  n: number
}

export interface ElevationResponse {
  /** Where "today" starts: the end of the last ≥4 h stop, or the 24 h cap. */
  start: string
  start_reason: 'stop' | 'cap'
  bucket_s: number
  buckets: ElevationBucket[]
  high: ElevationBucket | null
  low: ElevationBucket | null
  now: string
}

/** Today's bucketed elevation profile (the Drive HUD's records block). */
export function getPointsElevation(signal?: AbortSignal): Promise<ElevationResponse> {
  return getJSON<ElevationResponse>('/api/points/elevation', signal)
}

/** One area metric's value and where it came from. */
export interface RegionStat {
  value: number
  /** `acs` (Census 5-year) or `zillow`. */
  source: string
  /** The span the source states — `2020-2024`, `2026-10`. */
  period: string
}

/** A headline stat: the value plus the region it resolved at. */
export interface HeadlineStat extends RegionStat {
  region_id: string
  /** `place` / `cousub` = the town's own figure; anything else is a wider region's. */
  kind: string
  name: string
}

/** One layer of a settlement's region chain, with its own values. */
export interface RegionLayer {
  region_id: string
  kind: string
  name: string
  stats: Record<string, RegionStat>
}

/** A headline metric's yearly trail: `[period, value]` pairs, oldest first. */
export interface RegionHistory {
  region_id: string
  points: [string, number][]
  /** The national series over the same years. */
  us: [string, number][]
}

/** /api/places/<id>/stats — area statistics for one settlement. */
export interface PlaceStatsResponse {
  place_id: number
  /** Metric (`income`, `home_value`) → headline; a metric with no data is absent. */
  stats: Record<string, HeadlineStat>
  /** Metric → yearly series, for the headline metrics that have one (crime). */
  history: Record<string, RegionHistory>
  /** The chain nearest-first: town, county, metro, state, US. */
  layers: RegionLayer[]
  synced_at: string | null
}

/** Area statistics for one settlement (the Drive HUD's current-town readout). */
export function getPlaceStats(id: number, signal?: AbortSignal): Promise<PlaceStatsResponse> {
  return getJSON<PlaceStatsResponse>(`/api/places/${id}/stats`, signal)
}

/** One settlement from /api/places/nearby (the GeoNames population slice). */
export interface NearbyPlace {
  id: number
  name: string
  summary: string | null
  lat: number
  lon: number
  /** Resident count; null for a GNIS hamlet (tier 0). */
  population: number | null
  /** ×10 population band, 1 (under 1k) … 5 (1M+); 0 = GNIS hamlet, no population. */
  tier: number
  /** Importer's admin1 name (e.g. "Pennsylvania"), or null. */
  region: string | null
  /** ISO country code (e.g. "US"), or null. */
  country: string | null
  distance_m: number
  /** Initial great-circle bearing from the query point, degrees true. */
  bearing_deg: number
}

export interface NearbyResponse {
  center: { lat: number; lon: number }
  radii_km: number[]
  places: NearbyPlace[]
  count: number
  truncated: boolean
  synced_at: string | null
}

/**
 * Settlements around a point, each within its tier's visibility radius
 * (`radiiKm`: five km values for tiers 1–5 — the compass's own constants).
 */
export function getPlacesNearby(
  lat: number,
  lon: number,
  radiiKm: readonly number[],
  hamletsKm = 0,
  signal?: AbortSignal,
): Promise<NearbyResponse> {
  const query = qs({
    lat,
    lon,
    radii: radiiKm.map((r) => r.toFixed(1)).join(','),
    hamlets_km: hamletsKm.toFixed(1),
  })
  return getJSON<NearbyResponse>(`/api/places/nearby?${query}`, signal)
}

/** A value-index layer's scale: `value = index - offset`, colored by the ramp. */
export interface WeatherScale {
  unit: string
  offset: number
  /** Ramp stops as `[value, "#rrggbb"]`, ascending. */
  stops: [number, string][]
}

/** A raster weather layer's registry entry (mirrors /api/weather/layers). */
export interface WeatherRasterMeta {
  id: string
  kind: 'raster'
  label: string
  attribution: string
  /** Nominal spacing between frames. */
  cadence_ms: number
  /** How long a frame stays true after its instant. */
  max_age_ms: number
  retention_ms: number
  min_zoom: number
  max_zoom: number
  /** `[west, south, east, north]` degrees. */
  bounds: [number, number, number, number]
  /** `color` = server-colored tiles; `value` = the palette index is the value. */
  encoding: 'color' | 'value'
  scale: WeatherScale | null
  legend: { label: string; color: string }[]
  frames: { count: number; oldest: number | null; newest: number | null }
}

/** A vector weather layer's registry entry. */
export interface WeatherVectorMeta {
  id: string
  kind: 'vector'
  label: string
  attribution: string
  /** How far back the feature history reaches; null = latest snapshot only. */
  history_ms: number | null
}

/** The weather-layer registry as served. */
export interface WeatherLayers {
  generated_at: string
  layers: (WeatherRasterMeta | WeatherVectorMeta)[]
}

/** Fetch the weather-layer registry — the owner of every layer's time contract. */
export function getWeatherLayers(): Promise<WeatherLayers> {
  return getJSON<WeatherLayers>('/api/weather/layers')
}

/** A value-index layer's value at a point (mirrors /api/weather/<layer>/value). */
export interface WeatherValue {
  layer: string
  frame: number
  lat: number
  lon: number
  /** Null where the frame has no data. */
  value: number | null
  unit: string
}

/**
 * Read a value-index layer's value at a point from one archived frame.
 *
 * @param layer The backend layer id.
 * @param frame The frame key (epoch-ms) — the frame on screen.
 * @param lat Latitude in degrees.
 * @param lon Longitude in degrees.
 */
export function getWeatherValue(
  layer: string,
  frame: number,
  lat: number,
  lon: number,
): Promise<WeatherValue> {
  const query = qs({ lat: lat.toFixed(5), lon: lon.toFixed(5), frame: String(frame) })
  return getJSON<WeatherValue>(`/api/weather/${layer}/value?${query}`)
}

/** The weather-radar frame index (mirrors /api/weather/<layer>/frames). */
export interface WeatherFrames {
  layer: string
  generated_at: string
  count: number
  /** Newest/oldest frame instant (epoch-ms), or null when the archive is empty. */
  newest: number | null
  oldest: number | null
  /** Available frame instants (epoch-ms), newest first. */
  frames: number[]
}

/**
 * Fetch a weather layer's available frame instants inside a span.
 *
 * @param layer The raster layer id.
 * @param fromMs Span start (epoch-ms, inclusive).
 * @param toMs Span end (epoch-ms, inclusive).
 */
export function getWeatherFrames(layer: string, fromMs: number, toMs: number): Promise<WeatherFrames> {
  const query = qs({ start: new Date(fromMs).toISOString(), end: new Date(toMs).toISOString() })
  return getJSON<WeatherFrames>(`/api/weather/${layer}/frames?${query}`)
}

/** A vector weather layer's stored GeoJSON snapshot (mirrors /api/weather/<layer>/geojson). */
export type WeatherGeojson = FeatureCollection & { fetched_at: string | null }

/**
 * Fetch a vector weather layer's features active at any point inside a span
 * (mirrors /api/weather/<layer>/history). Each feature carries `start_ms` /
 * `end_ms`, the interval it was active over.
 *
 * @param layer The vector layer id.
 * @param fromMs Span start (epoch-ms, inclusive).
 * @param toMs Span end (epoch-ms, inclusive).
 */
export function getWeatherHistory(layer: string, fromMs: number, toMs: number): Promise<WeatherGeojson> {
  const query = qs({ start: new Date(fromMs).toISOString(), end: new Date(toMs).toISOString() })
  return getJSON<WeatherGeojson>(`/api/weather/${layer}/history?${query}`)
}

/** Fetch a vector weather layer's latest GeoJSON snapshot (warnings). */
export function getWeatherGeojson(layer: string): Promise<WeatherGeojson> {
  return getJSON<WeatherGeojson>(`/api/weather/${layer}/geojson`)
}

/** Per-metric presentation metadata, mirrored from api/sensor_schema.py METRIC_META. */
export interface MetricMeta {
  label: string
  unit: string
  dec: number
  chart: boolean
  color: string
  convert: string | null
  y_range: number[] | null
  group: string
  /** Default smoothing window (moving-average buckets); 0 = none. A floor, not a cap. */
  smooth: number
  /** How an integer-coded column decodes for display: 'enum', 'bitmask', or null. */
  codec: string | null
  /** code→label table for `codec` (string keys over JSON): value→label for 'enum',
   * mask→label for 'bitmask' (the '0' key is the all-clear label). Null when codec is null. */
  codes: Record<string, string> | null
}

export interface ReadingTableSpec {
  table: string
  metrics: string[]
}

export interface SensorLatest {
  timestamp: string
  [metric: string]: number | string | null
}

export interface SensorRow {
  id: number
  node: string
  type: string
  location: string | null
  description: string
  first_seen: string
  last_seen: string | null
  status: string
  latest: SensorLatest | null
}

/** The /api/sensors registry: rows with embedded latest readings + presentation meta. */
export interface SensorsResponse {
  sensors: SensorRow[]
  metrics: Record<string, ReadingTableSpec>
  meta: Record<string, MetricMeta>
}

/** Fetch the sensor registry (each row with its latest reading embedded). */
export function getSensors(): Promise<SensorsResponse> {
  return getJSON<SensorsResponse>('/api/sensors')
}

/** One bucketed metric series: METRIC_META presentation fields + an aligned value array. */
export interface TrendSeries {
  metric: string
  sensor_id: number
  column: string
  label: string
  unit: string
  color: string
  dec: number
  convert: string | null
  y_range: number[] | null
  group: string
  /** Default smoothing window (moving-average buckets) for this channel; 0 = none. */
  smooth: number
  /** Averaged value per bucket, aligned to the shared `x`; null for empty buckets. */
  values: (number | null)[]
  /** Per-bucket min/max (raw spread), aligned to `x`, for the optional envelope band. */
  min: (number | null)[]
  max: (number | null)[]
}

/** `/api/sensors/series`: a shared bucket grid (`x`, epoch ms) + overlaid metric series. */
export interface SensorSeriesResponse {
  start: string
  end: string
  bucket_ms: number
  x: number[]
  series: TrendSeries[]
}

/** Fetch bucketed, aligned trend series for overlaid metrics over a window. */
export function getSensorSeries(
  metrics: string[],
  start: string,
  end: string,
  buckets?: number
): Promise<SensorSeriesResponse> {
  const params = new URLSearchParams({ metrics: metrics.join(','), start, end })
  if (buckets != null) params.set('buckets', String(buckets))
  return getJSON<SensorSeriesResponse>(`/api/sensors/series?${params}`)
}

export interface SatPass {
  gnssid: number
  svid: number
  name: string
  system: string
  rise_unix: number
  rise_az: number
  peak_unix: number
  peak_az: number
  peak_el: number
  set_unix: number
  set_az: number
  duration_s: number
  in_progress: boolean
  max_snr: number | null
  used: boolean
}

export interface PassesResponse {
  observer: { lat: number; lon: number; alt: number; timestamp: string }
  generated: string
  horizon_hours: number
  mask_deg: number
  fit_window_hours: number
  counts: { observed: number; fit: number }
  passes: SatPass[]
}

/** Fetch predicted satellite passes for the given horizon (h) and mask (deg). */
export function getPasses(hours: number, mask: number): Promise<PassesResponse> {
  return getJSON<PassesResponse>(`/api/passes?hours=${hours}&mask=${mask}`)
}

/** Live ID-5100A main-band state. online:false carries reachable — true when the
 *  rig answered with a Hamlib error (on the bus but refusing reads, e.g. Repeater
 *  Mode; rprt is the raw code), false for a transport outage (daemon/cable/timeout). */
export interface RadioStatus {
  online: boolean
  reachable?: boolean
  rprt?: number | null
  service?: string
  error?: string
  freq_hz?: number
  mode?: string
  passband_hz?: number
  rawstr?: number | null
  levels?: { af?: number | null; sql?: number | null; rfpower?: number | null }
  tone_mode?: string
  ctcss_tone_hz?: number | null
  rptr_shift?: string
  rptr_offset_hz?: number | null
  dcd?: boolean
  ptt?: boolean
  dualwatch?: boolean | null
}

/** Fetch live radio state (always 200; check `online`). */
export function getRadioStatus(): Promise<RadioStatus> {
  return getJSON<RadioStatus>('/api/radio/status')
}

/** One VOX-captured transmission row. freq/mode tag the active main band at
 *  gate-open while the audio is the A+B mix — trust it only when dcd_main is 1.
 *  has_audio false = the retention pruner kept the row but dropped the WAV.
 *  waveform is a record-time envelope (0..255 bar heights) that survives the
 *  prune; null on rows recorded before the feature or when empty. */
export interface RadioTransmission {
  id: number
  started_utc: string
  ended_utc: string
  duration_s: number
  freq_hz: number | null
  /** Second band of a cross-band Repeater-Mode transmission (it went out on both
   *  freqs, inferred while CI-V was blocked); null for a normal single-band row. */
  freq_b_hz: number | null
  mode: string | null
  dcd_main: number | null
  peak_dbfs: number | null
  rms_dbfs: number | null
  lat: number | null
  lon: number | null
  waveform: number[] | null
  has_audio: boolean
  /** 1 = an operator transmission (console-sent, clean source); 0 = a received capture. */
  is_tx: number
}

/** One page of the transmission log; `total` counts all rows matching `minS`. */
export interface RadioTransmissionsPage {
  transmissions: RadioTransmission[]
  count: number
  total: number
}

/** Fetch a transmission-log page, newest first (keyset: pass the last id as beforeId). */
export function getRadioTransmissions(
  opts: { limit?: number; beforeId?: number; minS?: number } = {},
): Promise<RadioTransmissionsPage> {
  const query = qs({ limit: opts.limit, before_id: opts.beforeId, min_s: opts.minS })
  return getJSON<RadioTransmissionsPage>(`/api/radio/transmissions${query ? `?${query}` : ''}`)
}

/** URL of a transmission's WAV (the `<audio>` src; server supports Range). */
export function radioAudioUrl(id: number): string {
  return `/api/radio/transmissions/${id}/audio`
}

/** One staged soundboard clip: the filename (the transmit id) + a display label. */
export interface SoundboardClip {
  filename: string
  label: string
}

/** Transmit-console config: staged clips + the TTS engines available on the Pi. */
export interface TransmitConfig {
  clips: SoundboardClip[]
  engines: string[]
}

/** Fetch the transmit console's soundboard clips + available TTS engines. */
export function getSoundboard(): Promise<TransmitConfig> {
  return getJSON<TransmitConfig>('/api/radio/soundboard')
}

/** How PTT is triggered: `civ` = CI-V (blocked in Repeater Mode), `rts` = the
 *  Digirig RTS line (the only path that transmits while cross-band repeating). */
export type RadioKeyer = 'civ' | 'rts'

/** Transmit a soundboard clip or a TTS phrase; resolves to the new log row id.
 *  `settle_ms` = post-key delay before audio; `rate` = TTS speed (<1 slower);
 *  `keyer` = the PTT path (default `civ`).
 *  Throws Error(message) on a rig refusal / busy transmit / render failure. */
export function transmitRadio(
  body:
    | { clip: string; settle_ms?: number; keyer?: RadioKeyer }
    | { text: string; engine?: string; rate?: number; settle_ms?: number; keyer?: RadioKeyer },
): Promise<{ ok: boolean; id: number }> {
  return sendJSON<{ ok: boolean; id: number }>('/api/radio/transmit', 'POST', body)
}

/** POST a radio control write; throws Error(message) on a rig/daemon refusal. */
// ── Points (the map trail, processed track_points tier) ──

/** `/api/points` response: size-aware decimated track points + a truncation flag. */
export interface PointsResponse {
  points: TrackPoint[]
  truncated?: boolean
  /** Data-gap intervals overlapping the window (see geo.trailFC). */
  gaps?: TrackGap[]
}

/** Trail/history for a time window (stops always kept; moving thinned by importance). */
export function getPoints(start: string, end: string, limit = 5000): Promise<PointsResponse> {
  const params = new URLSearchParams({ start, end, limit: String(limit) })
  return getJSON<PointsResponse>(`/api/points?${params}`)
}

/** The single most-recent raw fix (live position). */
export function getPointsLatest(): Promise<TrackPoint | null> {
  return getJSON<TrackPoint | null>('/api/points/latest')
}

/** POST a radio control write; throws Error(server message) on refusal. */
export function postRadio(path: string, body: unknown): Promise<void> {
  return sendJSON<void>(path, 'POST', body)
}

// ── Fridge (Dometic CFX3 control plane + stored DC history) ──

/** A setpoint range in °C, as the fridge reports it. */
export interface FridgeRange {
  min_c: number
  max_c: number
}

/** One zone's firmware-constant setpoint ranges. */
export interface FridgeZoneRanges {
  allowed: FridgeRange | null
  recommended: FridgeRange | null
}

/** The reader's latest stored snapshot row (timestamp + the fridge metric columns). */
export interface FridgeReading {
  timestamp: string
  [metric: string]: string | number | null
}

/** `/api/fridge/status`: DB snapshot + registry liveness + cached firmware constants. */
export interface FridgeStatus {
  online: boolean
  status: string
  last_seen: string | null
  reading: FridgeReading | null
  ranges: { comp0: FridgeZoneRanges; comp1: FridgeZoneRanges } | null
  /** The fridge's own display unit: 0 = °C, 1 = °F; null until fetched. */
  temp_unit: number | null
}

/** One stored DC-history bucket (`ts` = bucket start, canonical ms-UTC). */
export interface FridgeHistoryPoint {
  ts: string
  dc_current_a: number | null
}

/** `/api/fridge/history`: the retained fridge_history tier for one span. */
export interface FridgeHistoryResponse {
  span: string
  bucket_s: number
  points: FridgeHistoryPoint[]
  updated_at: string | null
}

/** Fetch fridge control-page state (always 200; check `online` + reading age). */
export function getFridgeStatus(): Promise<FridgeStatus> {
  return getJSON<FridgeStatus>('/api/fridge/status')
}

/** Fetch stored DC power-usage buckets for a span (optionally bounded). */
export function getFridgeHistory(
  span: 'hour' | 'day' | 'week',
  start?: string,
  end?: string,
): Promise<FridgeHistoryResponse> {
  const params = qs({ span, start, end })
  return getJSON<FridgeHistoryResponse>(`/api/fridge/history?${params}`)
}

/** POST a fridge control write; resolves to the live read-back payload. */
export function postFridge(path: string, body: unknown): Promise<Record<string, unknown>> {
  return sendJSON<Record<string, unknown>>(path, 'POST', body)
}

// ── Annotations (map view) ──

/** A user-curated annotation. `end_time` null ⇒ point bookmark; else a range. */
export interface Annotation {
  id: number
  name: string
  notes: string | null
  start_time: string
  end_time: string | null
  point_count: number | null
}

/** The fields accepted when creating an annotation (range omits/nulls `end_time`). */
export interface NewAnnotation {
  name: string
  start_time: string
  end_time?: string | null
  notes?: string
}

/** Send a JSON body (or none) and parse the reply; throws Error(message) on failure. */
async function sendJSON<T>(url: string, method: string, body?: unknown): Promise<T> {
  const resp = await fetch(url, {
    method,
    headers: body !== undefined ? { 'Content-Type': 'application/json' } : undefined,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  })
  if (resp.status === 204) return undefined as T
  const data = (await resp.json().catch(() => ({}))) as { error?: string }
  if (!resp.ok) throw new Error(data.error ?? `HTTP ${resp.status}`)
  return data as T
}

/** List every annotation (all history; the frontend windows them client-side). */
export function getAnnotations(): Promise<{ annotations: Annotation[] }> {
  return getJSON<{ annotations: Annotation[] }>('/api/annotations')
}

/** Create an annotation (point bookmark or range); returns the stored row. */
export function createAnnotation(data: NewAnnotation): Promise<Annotation> {
  return sendJSON<Annotation>('/api/annotations', 'POST', data)
}

/** Patch an annotation's name/notes/bounds; returns the updated row. */
export function updateAnnotation(
  id: number,
  data: { name?: string; notes?: string; start_time?: string; end_time?: string | null },
): Promise<Annotation> {
  return sendJSON<Annotation>(`/api/annotations/${id}`, 'PATCH', data)
}

/** Delete an annotation. */
export function deleteAnnotation(id: number): Promise<void> {
  return sendJSON<void>(`/api/annotations/${id}`, 'DELETE')
}

/** A failed request that got an HTTP answer; `status` says which kind. */
export class HttpError extends Error {
  /** The response's HTTP status. */
  readonly status: number

  constructor(message: string, status: number) {
    super(message)
    this.name = 'HttpError'
    this.status = status
  }
}

/** Where a memo's transcript stands: no audio yet, queued, written, or given up on. */
export type MemoTranscriptState = 'none' | 'pending' | 'done' | 'failed'

/** A voice memo's metadata row; the recording itself is fetched by id. */
export interface Memo {
  id: number
  /** When capture started — server clock, canonical ms-UTC. */
  timestamp: string
  /** The van's position at that instant; null when there was no fresh fix. */
  lat: number | null
  lon: number | null
  /** Course over ground, degrees true. */
  heading: number | null
  /** Ground speed, m/s. */
  speed: number | null
  /** The capture device's label (`browser`, later `pi`). */
  source: string
  duration_s: number | null
  mime: string | null
  /** 0..255 bar heights, the radio log's envelope; null until derived. */
  waveform: number[] | null
  transcript: string | null
  transcript_state: MemoTranscriptState
  transcript_model: string | null
  title: string
  notes: string
  created_at: string
  has_audio: boolean
}

/**
 * Create a memo at the van's current position and the server's current time.
 * Call it the moment capture starts — the row is the *where* and *when*; the
 * audio follows through {@link putMemoAudio}.
 */
export function createMemo(): Promise<Memo> {
  return sendJSON<Memo>('/api/memos', 'POST')
}

/**
 * Attach a memo's recording. Safe to repeat.
 *
 * Args:
 *   id: The memo created by {@link createMemo}.
 *   audio: The recorder's output; its `type` is sent as the content type.
 *   durationS: Capture length in seconds as the client measured it.
 *
 * Throws:
 *   HttpError when the server answers with a failure status; the fetch's own
 *   error when no answer arrives.
 */
export async function putMemoAudio(id: number, audio: Blob, durationS: number): Promise<Memo> {
  const resp = await fetch(`/api/memos/${id}/audio?${qs({ duration_s: durationS.toFixed(2) })}`, {
    method: 'PUT',
    headers: { 'Content-Type': audio.type },
    body: audio,
  })
  const data = (await resp.json().catch(() => ({}))) as Memo & { error?: string }
  if (!resp.ok) throw new HttpError(data.error ?? `HTTP ${resp.status}`, resp.status)
  return data
}

/** One memo's metadata — how a client watches its transcript arrive. */
export function getMemo(id: number): Promise<Memo> {
  return getJSON<Memo>(`/api/memos/${id}`)
}

/** Delete a memo and its audio. */
export function deleteMemo(id: number): Promise<void> {
  return sendJSON<void>(`/api/memos/${id}`, 'DELETE')
}

/** Per-window drive summary (derived OBD fuel ÷ GPS-track distance + speed/time). */
export interface ObdEconomy {
  mpg: number | null
  distance_mi: number
  fuel_gallons: number
  max_speed_kph: number | null
  engine_on_s: number
  moving_s: number
  idle_s: number
  n_obd_rows: number
  n_track_points: number
  calibrated: boolean
}

/** Fetch fuel economy over a window (pass an annotation's bounds for per-trip MPG). */
export function getObdEconomy(start: string, end: string): Promise<ObdEconomy> {
  const params = new URLSearchParams({ start, end })
  return getJSON<ObdEconomy>(`/api/obd/economy?${params}`)
}

/** All drone flights with their thinned tracks embedded (the map-overlay read). */
export function getDroneFlights(): Promise<{ flights: DroneFlight[] }> {
  return getJSON<{ flights: DroneFlight[] }>('/api/drone/flights')
}

// ── Phone location history (Google Timeline import) ──

/** One breadcrumb vertex; `activity_type` is the covering trip mode (color-by-mode). */
export interface PhonePoint {
  lat: number
  lon: number
  importance: number
  activity_type: string | null
}

/** A breadcrumb path (one contiguous Timeline segment) with its thinned points. */
export interface PhonePath {
  id: number
  start_time: string
  end_time: string
  n_points: number
  points?: PhonePoint[]
}

/** A place visit from the semantic layer. */
export interface PhoneVisit {
  id: number
  start_time: string
  end_time: string
  lat: number
  lon: number
  place_id: string | null
  semantic_type: string | null
  probability: number | null
}

export interface PhoneTracksResponse {
  paths: PhonePath[]
  truncated?: boolean
}

export interface PhonePlacesResponse {
  visits: PhoneVisit[]
  activities: unknown[]
  truncated?: boolean
}

/** Breadcrumb paths overlapping the window, thinned points embedded. */
export function getPhoneTracks(start: string, end: string): Promise<PhoneTracksResponse> {
  const params = new URLSearchParams({ start, end })
  return getJSON<PhoneTracksResponse>(`/api/phone/tracks?${params}`)
}

/** Place visits (+ activities) overlapping the window. */
export function getPhonePlaces(start: string, end: string): Promise<PhonePlacesResponse> {
  const params = new URLSearchParams({ start, end })
  return getJSON<PhonePlacesResponse>(`/api/phone/places?${params}`)
}

// ── Phone live tier (OwnTracks Recorder sync — plans/phone-tracking-plan.md) ──

/** One live-tier fix pulled from the OwnTracks Recorder. */
export interface OwntracksPoint {
  user: string
  device: string
  timestamp: string
  lat: number
  lon: number
  accuracy: number | null
  altitude: number | null
  velocity: number | null
  battery: number | null
}

/** The most recent fix per device (the live-marker read). */
export interface OwntracksLatest extends OwntracksPoint {
  synced_at: string
}

export interface OwntracksResponse {
  points: OwntracksPoint[]
  count: number
  truncated: boolean
}

export interface OwntracksLatestResponse {
  devices: OwntracksLatest[]
  count: number
}

/** Live-tier phone points inside the window, oldest first. */
export function getOwntracks(start: string, end: string): Promise<OwntracksResponse> {
  const params = new URLSearchParams({ start, end })
  return getJSON<OwntracksResponse>(`/api/phone/owntracks?${params}`)
}

/** The most recent fix per device, regardless of the time window. */
export function getOwntracksLatest(): Promise<OwntracksLatestResponse> {
  return getJSON<OwntracksLatestResponse>('/api/phone/owntracks/latest')
}

// ── Places (the POI tier: NPS + RIDB federal sources + the broad OSM extract) ──

export type PlaceKind =
  | 'park'
  | 'thingstodo'
  | 'tour'
  | 'visitorcenter'
  | 'campground'
  | 'site' // NPS places assets: waysides, monuments, historic buildings
  // RIDB (recreation.gov) kinds — the other federal agencies (FS/USACE/BLM/FWS…):
  | 'recarea' // the park-analog container (forest, lake project, refuge)
  | 'facility' // the generic place type: trailheads, cabins, boat ramps, day-use sites
  | 'permit' // permit/timed-entry requirements, kept as planning signals
  // OSM kinds are the open-ended primary tag ('amenity=cafe', 'natural=peak', …);
  // `& {}` keeps the federal literals in autocomplete while admitting them.
  | (string & {})

/** Unified taxonomy category (plan decision 11) — one axis across every source. */
export type PlaceCategory =
  | 'park'
  | 'outdoors'
  | 'camping'
  | 'attraction'
  | 'historic'
  | 'landmark'
  | 'recreation'
  | 'lodging'
  | 'food_drink'
  | 'grocery'
  | 'shopping'
  | 'automotive'
  | 'transport'
  | 'health'
  | 'emergency'
  | 'civic'
  | 'services'
  | 'utility'
  // GNIS populated places (plan decision 20) — towns searchable by name.
  | 'community'

/** Another source's row for the same physical feature (display-time twin). */
export interface PlaceTwin {
  id: number
  source: string
  source_id: string
  source_kind: PlaceKind
}

/** One POI list row (queryable columns + summary teaser; details fetched per-row). */
export interface Place {
  id: number
  source: string
  source_kind: PlaceKind
  source_id: string
  park_code: string | null
  name: string
  /** Null for the few rows whose kind and park both lack a coordinate. */
  lat: number | null
  lon: number | null
  summary: string | null
  /** When this row was last synced from its source — the UI wears this age. */
  synced_at: string
  /** Unified taxonomy category; null = a kind not yet mapped (never pinned). */
  category: PlaceCategory | null
  /** Pin-zoom tier: 1 major destination … 5 micro furniture (search-only). */
  rank: number | null
  /** Cross-source rows this one absorbed in the page (richer source wins). */
  twins?: PlaceTwin[]
}

/** A self-guided tour stop; lat/lon joined from the NPS `places` asset at import. */
export interface TourStop {
  ordinal: number
  assetName: string
  significance: string | null
  audioTranscript: string | null
  audioFileUrl: string | null
  directionsToNextStop: string | null
  lat: number | null
  lon: number | null
}

/** One facility location's hours: a weekday→text map plus dated exceptions. */
export interface OperatingHours {
  name?: string
  description?: string
  standardHours?: Record<string, string>
  exceptions?: {
    name?: string
    startDate?: string
    endDate?: string
    exceptionHours?: Record<string, string>
  }[]
}

/**
 * The trimmed source record (display-only structure). Kind-specific keys pass
 * through as published — only the fields the detail sheet renders are typed.
 */
export interface PlaceDetails {
  description?: string
  operatingHours?: OperatingHours[]
  amenities?: string[]
  fees?: { cost?: string; title?: string; description?: string }[]
  stops?: TourStop[]
  durationMin?: string
  durationMax?: string
  durationUnit?: string
  // RIDB fields (normalized at import; all optional — NPS rows never carry them):
  directions?: string
  feeText?: string
  phone?: string
  org?: string
  recAreaName?: string
  city?: string
  state?: string
  reservable?: boolean
  stayLimit?: string
  activities?: string[]
  /** Per-campground aggregate; equipment max lengths in feet where length matters. */
  campsites?: { count: number; equipment: { name: string; maxLengthFt?: number }[] }
  [key: string]: unknown
}

/** One type-refinement facet: a `source_kind` and how many in-scope rows carry it. */
export interface PlaceFacet {
  kind: PlaceKind
  count: number
}

export interface PlacesResponse {
  places: Place[]
  count: number
  truncated: boolean
  /** Present only with `facets: true`; counts scope to every filter except `kinds`. */
  facets?: PlaceFacet[]
  /** True when the facet sample capped — counts are proportions, not totals. */
  facets_sampled?: boolean
}

/** One expanded event occurrence; park-local calendar date, not the ms-UTC axis. */
export interface EventOccurrence {
  date: string
  time_start: string | null
  time_end: string | null
}

/** An event with its matching occurrences (SQLite booleans arrive as 0/1). */
export interface PlaceEvent {
  id: number
  source: string
  source_id: string
  park_code: string | null
  name: string
  lat: number | null
  lon: number | null
  location_text: string | null
  is_free: number | null
  needs_reservation: number | null
  synced_at: string
  dates: EventOccurrence[]
}

export interface PlaceEventsResponse {
  events: PlaceEvent[]
  count: number
  truncated: boolean
}

/**
 * POI list; all filters optional. `q` is FTS token-prefix search ('creek'
 * matches "Clear Creek Trail", mid-token substrings don't); with `q`, results
 * order match → rank → distance-to-`center` (pass the map center or current
 * fix as `lon,lat`). `maxRank` is the pin-zoom gate — mandatory for broad
 * viewport reads (rank 5 is search-only micro furniture).
 */
export function getPlaces(opts: {
  bbox?: string
  kinds?: PlaceKind[]
  categories?: PlaceCategory[]
  maxRank?: number
  center?: string
  /** Circle scope in metres — requires `center`, mutually exclusive with `bbox`. */
  radius?: number
  park?: string
  q?: string
  limit?: number
  facets?: boolean
  signal?: AbortSignal
}): Promise<PlacesResponse> {
  const params = qs({
    bbox: opts.bbox,
    radius: opts.radius,
    kind: opts.kinds?.length ? opts.kinds.join(',') : undefined,
    category: opts.categories?.length ? opts.categories.join(',') : undefined,
    max_rank: opts.maxRank,
    center: opts.center,
    park: opts.park,
    q: opts.q,
    limit: opts.limit,
    facets: opts.facets ? '1' : undefined,
  })
  return getJSON<PlacesResponse>(`/api/places?${params}`, opts.signal)
}

/**
 * Cached Wikipedia summary for a place (offline; CC BY-SA 4.0 — the detail
 * sheet must attribute). The thumbnail bytes live behind /api/places/:id/photo.
 */
export interface PlaceWiki {
  title: string
  lang: string
  extract: string
  page_url: string | null
  has_thumb: boolean
  fetched_at: string
}

/** One POI with its full parsed details (tour stops, hours, amenities, fees). */
export function getPlace(id: number): Promise<Place & { details: PlaceDetails; wiki: PlaceWiki | null }> {
  return getJSON<Place & { details: PlaceDetails; wiki: PlaceWiki | null }>(`/api/places/${id}`)
}

/**
 * Resolve a (source, source_id) natural key to its tier row id — the basemap
 * tap-through bridge. Null when the tier doesn't carry the feature (vintage
 * skew or an excluded kind); the caller shows the minimal tile-attrs sheet.
 */
export async function lookupPlace(source: string, sourceId: string): Promise<number | null> {
  const params = new URLSearchParams({ source, source_id: sourceId })
  const resp = await fetch(`/api/places/lookup?${params}`)
  if (resp.status === 404) return null
  if (!resp.ok) throw new Error(`lookup failed: ${resp.status}`)
  return ((await resp.json()) as { id: number }).id
}

/** One event with parsed details and its full occurrence list. */
export function getPlaceEvent(
  id: number,
): Promise<PlaceEvent & { details: Record<string, unknown> }> {
  return getJSON<PlaceEvent & { details: Record<string, unknown> }>(
    `/api/places/events/${id}`,
  )
}

/** Event occurrences in a calendar-date window (`YYYY-MM-DD`), grouped per event. */
export function getPlaceEvents(opts: {
  start?: string
  end?: string
  bbox?: string
  park?: string
  limit?: number
}): Promise<PlaceEventsResponse> {
  const params = qs({
    start: opts.start,
    end: opts.end,
    bbox: opts.bbox,
    park: opts.park,
    limit: opts.limit,
  })
  return getJSON<PlaceEventsResponse>(`/api/places/events?${params}`)
}

/** Fetch the network-docs file tree (empty when the vault is unconfigured). */
export function getDocsTree(): Promise<DocsTree> {
  return getJSON<DocsTree>('/api/docs/tree')
}

/** One vault file's raw markdown plus the ETag the editor echoes back on save. */
export interface DocFile {
  content: string
  etag: string
}

/** Fetch one vault file's raw markdown body (+ content-hash ETag). */
export async function getDocFile(path: string): Promise<DocFile> {
  const resp = await fetch(`/api/docs/file?path=${encodeURIComponent(path)}`)
  if (!resp.ok) throw new Error(`/api/docs/file → ${resp.status}`)
  return { content: await resp.text(), etag: resp.headers.get('ETag') ?? '' }
}

/** Result of saving a vault file: whether the edit landed in a git commit. */
export interface DocSaveResult {
  committed: boolean
  etag: string
}

/**
 * Overwrite one existing vault file (edit-only; auto-committed server-side).
 * Throws `'conflict'` on a stale ETag — the file changed since it was loaded.
 */
export async function putDocFile(
  path: string,
  content: string,
  etag: string,
): Promise<DocSaveResult> {
  const resp = await fetch(`/api/docs/file?path=${encodeURIComponent(path)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'text/markdown', 'If-Match': etag },
    body: content,
  })
  if (resp.status === 409) throw new Error('conflict')
  if (!resp.ok) throw new Error(`/api/docs/file → ${resp.status}`)
  const body = (await resp.json()) as { committed: boolean }
  return { committed: body.committed, etag: resp.headers.get('ETag') ?? '' }
}

/** One update run's bookkeeping row (status derived server-side from pid liveness). */
export interface DataRun {
  id: number
  chunk: string
  status: 'running' | 'ok' | 'failed' | 'cancelled'
  started: string
  finished: string | null
  exit_code: number | null
}

/** A staged transfer file waiting in the staging dir. */
export interface DataStaged {
  path: string
  size_bytes: number
  mtime_unix: number
}

/** Per-chunk runnability, derived from the runner's job table + staging dir. */
export interface DataRunState {
  supported: boolean
  requires_staged: boolean
  staged: DataStaged | null
  runnable: boolean
}

/** One offline-data chunk's derived freshness (the /data drill-in row). */
export interface DataChunk {
  id: string
  label: string
  section: string
  /** Target update path: pi_run | staged_file | recipe_only | readonly. */
  action: string
  cadence: string
  transfer: string | null
  stale_days: number | null
  synced_at: string | null
  age_days: number | null
  state: 'ok' | 'stale' | 'missing' | 'error'
  /** Probe-specific facts (row counts, file sizes, paths). */
  detail: Record<string, unknown>
  /** Derived ordering warnings (e.g. GNIS predating the OSM slice). */
  warnings: string[]
  run: DataRunState
  last_run: DataRun | null
  error?: string
}

export interface DataStatus {
  generated_at: string
  chunks: DataChunk[]
  active_run: DataRun | null
}

/** Fetch offline-data freshness for every registered chunk. */
export function getDataStatus(): Promise<DataStatus> {
  return getJSON<DataStatus>('/api/data/status')
}

/** Spawn a detached update run; throws Error(server message) on 400/409/500. */
export function startDataUpdate(chunk: string, force = false): Promise<{ run: DataRun }> {
  return sendJSON<{ run: DataRun }>(`/api/data/update/${chunk}`, 'POST', { force })
}

/** One run's row + its log tail. */
export function getDataRun(id: number, lines = 40): Promise<{ run: DataRun; log: string }> {
  return getJSON<{ run: DataRun; log: string }>(`/api/data/runs/${id}?lines=${lines}`)
}

/** SIGTERM a running update; throws Error(server message) when not running. */
export function cancelDataRun(id: number): Promise<{ cancelled: number }> {
  return sendJSON<{ cancelled: number }>(`/api/data/runs/${id}/cancel`, 'POST')
}

// ── Broadcast (event-day feed config reference; .claude/modules/broadcast.md) ──

/** Fetch every feed's copy-ready config (secrets interpolated server-side). */
export function getBroadcastFeeds(): Promise<BroadcastFeeds> {
  return getJSON<BroadcastFeeds>('/api/broadcast/feeds')
}

/** Fetch two-sides live status for every feed (van hub live; cloud is P3). */
export function getBroadcastStatus(): Promise<BroadcastStatus> {
  return getJSON<BroadcastStatus>('/api/broadcast/status')
}

/** Fetch recent MediaMTX journal lines for a hub (the raw diagnostic panel). */
export function getBroadcastLogs(hub = 'van', lines = 200): Promise<BroadcastLogs> {
  return getJSON<BroadcastLogs>(`/api/broadcast/logs?hub=${hub}&lines=${lines}`)
}

// ── Cameras (the van's Dahua cams via the MediaMTX hub) ──

/** One viewable camera: fleet node, UI label, and MediaMTX hub path (`cam-<pos>`;
 *  `<path>-hd` is the 720p expand feed). */
export interface Camera {
  node: string
  label: string
  path: string
  /** Belongs on the driving multiview wall (blind-spot + rear feeds). */
  driving: boolean
}

/** Fetch the viewable camera list for the grid. */
export function getCameras(): Promise<{ cameras: Camera[] }> {
  return getJSON<{ cameras: Camera[] }>('/api/cameras')
}
