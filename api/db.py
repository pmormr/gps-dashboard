import os
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

# Canonical timestamp formatting lives in common.timefmt (a project-wide
# convention, not a database concern); re-exported here for the many call sites
# that import these from api.db.
from common.timefmt import (
    canonical_timestamp as canonical_timestamp,
)
from common.timefmt import (
    format_canonical as format_canonical,
)
from common.timefmt import (
    now_canonical as now_canonical,
)

DB_PATH = Path(os.environ.get('GPS_DB_PATH', Path.home() / 'gps_history.db'))

#: Explicit places-sidecar override (env / tools / tests). When None, the sidecar
#: rides beside the main DB (places_db_path) — a derived default on purpose: every
#: process that opens a connection (app, logger, processor, ingest…) resolves the
#: same pair of files by construction, so no unit file can drift and, e.g.,
#: initialise a divergent sidecar file.
_env_places = os.environ.get('GPS_PLACES_DB_PATH')
PLACES_DB_PATH: Path | None = Path(_env_places) if _env_places else None


def places_db_path() -> Path:
    """Resolve the places sidecar path: ``PLACES_DB_PATH`` override, else beside ``DB_PATH``."""
    return PLACES_DB_PATH if PLACES_DB_PATH is not None else DB_PATH.parent / 'places.db'


def apply_path_overrides(db: str | None = None, places_db: str | None = None) -> None:
    """Point the module at explicit DB paths from a CLI ``--db``/``--places-db``.

    Tools mutate the module-level ``DB_PATH``/``PLACES_DB_PATH`` globals so every
    ``get_connection()`` in the process resolves the overridden files. This
    centralizes that global mutation (and the footgun of doing it by hand) so a
    ``--db``-taking tool is one call, not a copied ``if args.db: api.db.DB_PATH = ...``
    block. A ``None`` (the argparse default when the flag is absent) leaves the
    corresponding global at its env-derived default.

    Args:
        db: Main SQLite DB path override, or None to leave ``DB_PATH`` unchanged.
        places_db: Places sidecar path override, or None to leave ``PLACES_DB_PATH``
            unchanged.
    """
    global DB_PATH, PLACES_DB_PATH
    if db:
        DB_PATH = Path(db)
    if places_db:
        PLACES_DB_PATH = Path(places_db)


def get_connection() -> sqlite3.Connection:
    """Open the main DB with the places sidecar ATTACHed as ``places_db``.

    The places tier (rebuildable POI data, kept out of the backup path) lives in
    its own file; ATTACH auto-creates it when missing. Invariant: no write
    transaction may span both files — cross-file commits are not crash-atomic in
    WAL mode. Tier writes touch only ``places_db``; everything else only ``main``.
    """
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA synchronous=NORMAL')
    conn.execute('PRAGMA busy_timeout=30000')
    conn.execute('ATTACH DATABASE ? AS places_db', (str(places_db_path()),))
    # journal_mode is a persistent per-file property, but setting it is cheap and
    # keeps a sidecar created by any code path in WAL (merges must not block reads).
    conn.execute('PRAGMA places_db.journal_mode=WAL')
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS gps_points (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            lat       REAL NOT NULL,
            lon       REAL NOT NULL,
            speed     REAL,
            altitude  REAL,
            track     REAL,
            epx       REAL,
            epy       REAL,
            epv       REAL,
            eps       REAL,
            climb     REAL,
            mode      INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_gps_points_timestamp
            ON gps_points(timestamp);

        CREATE TABLE IF NOT EXISTS annotations (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL,
            start_time TEXT NOT NULL,
            end_time   TEXT,
            notes      TEXT DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_annotations_start_time
            ON annotations(start_time);

        -- Spoken notes pinned to where the van was when they were said. User-
        -- authored and not rebuildable, like annotations — which is why the
        -- audio is a BLOB here and not a file: it rides the DB backup. The row
        -- is created the instant capture starts (timestamp = server time,
        -- lat/lon/heading/speed = the latest raw fix, NULL when stale) and the
        -- audio arrives in a second request, so a failed upload never loses
        -- where/when and a memo without audio is the same object. audio holds
        -- the capture source's original bytes, mime says what they are.
        -- duration_s is the client's elapsed time until a worker overwrites it
        -- with the decoded length. waveform is the radio log's JSON envelope
        -- (0..255 bars), NULL until derived. transcript_state: none (no audio)
        -- | pending | done | failed; transcript_model names what wrote the
        -- transcript ('manual' for a hand edit). Never SELECT * here — list
        -- reads must not drag the BLOBs along.
        CREATE TABLE IF NOT EXISTS voice_memos (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp        TEXT NOT NULL,
            lat              REAL,
            lon              REAL,
            heading          REAL,
            speed            REAL,
            source           TEXT NOT NULL DEFAULT 'browser',
            duration_s       REAL,
            mime             TEXT,
            audio            BLOB,
            waveform         TEXT,
            transcript       TEXT,
            transcript_state TEXT NOT NULL DEFAULT 'none',
            transcript_model TEXT,
            title            TEXT NOT NULL DEFAULT '',
            notes            TEXT NOT NULL DEFAULT '',
            created_at       TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_voice_memos_timestamp
            ON voice_memos(timestamp);

        CREATE TABLE IF NOT EXISTS sensors (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            node        TEXT NOT NULL,
            type        TEXT NOT NULL,
            location    TEXT,
            description TEXT DEFAULT '',
            first_seen  TEXT NOT NULL,
            last_seen   TEXT,
            status      TEXT DEFAULT 'unknown',
            UNIQUE(node, type)
        );

        CREATE TABLE IF NOT EXISTS bme680_readings (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            sensor_id             INTEGER NOT NULL,
            timestamp             TEXT NOT NULL,
            temp_c                REAL,
            humidity_pct          REAL,
            dew_point_c           REAL,
            abs_humidity_gm3      REAL,
            heat_index_c          REAL,
            pressure_hpa          REAL,
            gas_ohms              REAL,
            iaq                   REAL,
            iaq_accuracy          INTEGER,
            co2_equivalent        REAL,
            breath_voc_equivalent REAL
        );
        CREATE INDEX IF NOT EXISTS idx_bme680_sensor_time
            ON bme680_readings(sensor_id, timestamp);
        CREATE INDEX IF NOT EXISTS idx_bme680_time
            ON bme680_readings(timestamp);

        -- OBD-II vehicle telemetry (the van as a sensor), ingested over MQTT like
        -- bme680. Wide per-type readings table on the canonical ms grid so rows join
        -- gps_points/track_points directly. fuel_rate_lph is a reserved placeholder,
        -- stored NULL: the Pentastar has no 015E PID, so fuel rate is derived at
        -- read time (common/obd.py, serving /api/obd/economy). Column set mirrors
        -- api/sensor_schema.py's 'obd' metrics.
        CREATE TABLE IF NOT EXISTS obd_readings (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            sensor_id             INTEGER NOT NULL,
            timestamp             TEXT NOT NULL,
            rpm                   REAL,
            speed_kph             REAL,
            engine_load_pct       REAL,
            throttle_pct          REAL,
            coolant_c             REAL,
            intake_c              REAL,
            ambient_air_c         REAL,
            map_kpa               REAL,
            barometric_kpa        REAL,
            fuel_level_pct        REAL,
            fuel_rate_lph         REAL,
            voltage_v             REAL,
            run_time_s            REAL,
            short_fuel_trim_1_pct REAL,
            long_fuel_trim_1_pct  REAL,
            short_fuel_trim_2_pct REAL,
            long_fuel_trim_2_pct  REAL,
            absolute_load_pct     REAL,
            commanded_equiv_ratio REAL
        );
        CREATE INDEX IF NOT EXISTS idx_obd_sensor_time
            ON obd_readings(sensor_id, timestamp);
        CREATE INDEX IF NOT EXISTS idx_obd_time
            ON obd_readings(timestamp);

        -- Victron house-power telemetry (the van's electrical system as a sensor),
        -- ingested over MQTT like obd/bme680. Bridged from the Venus OS GX device's
        -- own MQTT broker by sensors/victron_reader.py (one row per 30s snapshot) onto
        -- the canonical ms grid, so rows join gps_points/track_points for per-trip
        -- energy analysis. State/source columns are enums (INTEGER); the rest are
        -- measurements. Column set mirrors api/sensor_schema.py's 'victron' metrics.
        CREATE TABLE IF NOT EXISTS victron_readings (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            sensor_id            INTEGER NOT NULL,
            timestamp            TEXT NOT NULL,
            battery_soc          REAL,
            battery_voltage      REAL,
            battery_current      REAL,
            battery_power        REAL,
            battery_temp_c       REAL,
            consumed_ah          REAL,
            time_to_go_s         REAL,
            battery_state        INTEGER,
            pv_power             REAL,
            pv_voltage           REAL,
            pv_yield_today_kwh   REAL,
            solar_state          INTEGER,
            dc_system_power      REAL,
            ac_in_power          REAL,
            ac_in_current        REAL,
            ac_in_source         INTEGER,
            ac_consumption_power REAL,
            vebus_state          INTEGER,
            vebus_mode           INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_victron_sensor_time
            ON victron_readings(sensor_id, timestamp);
        CREATE INDEX IF NOT EXISTS idx_victron_time
            ON victron_readings(timestamp);

        -- Raspberry Pi host metrics (the Pi as a sensor), ingested over MQTT like the
        -- other streams. Published by sensors/system_reader.py (one row per 30s snapshot)
        -- from stdlib /proc + /sys + vcgencmd reads, so rows join gps_points on the
        -- canonical ms grid. `throttled` is the raw vcgencmd get_throttled bitmask
        -- (0 = healthy; INTEGER like the Victron enum columns); the *_now columns are
        -- its live (currently-active) bits split into 0/1 channels at poll time, so
        -- "when did it throttle" is a chartable series rather than a sticky since-boot
        -- flag. Column set mirrors api/sensor_schema.py's 'system' metrics.
        CREATE TABLE IF NOT EXISTS system_readings (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            sensor_id         INTEGER NOT NULL,
            timestamp         TEXT NOT NULL,
            cpu_temp_c        REAL,
            load_1m           REAL,
            mem_used_pct      REAL,
            disk_root_pct     REAL,
            disk_nvme_pct     REAL,
            disk_nvme_free_gb REAL,
            uptime_s          REAL,
            throttled         INTEGER,
            undervolt_now     INTEGER,
            freq_capped_now   INTEGER,
            throttled_now     INTEGER,
            temp_limit_now    INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_system_sensor_time
            ON system_readings(sensor_id, timestamp);
        CREATE INDEX IF NOT EXISTS idx_system_time
            ON system_readings(timestamp);

        -- OpenWrt router telemetry (network infrastructure as a sensor), ingested
        -- over MQTT like the other streams. Published by sensors/openwrt_reader.py
        -- (one SSH round-trip per snapshot; node = the router's vault hostname, e.g.
        -- van-edge). wan_up is a 0/1 enum; *_kbps are reader-side counter deltas
        -- (NULL on the first poll and across a router reboot); wan_ping_ms is NULL
        -- when the internet is unreachable — distinct from wan_up (interface state).
        -- Column set mirrors api/sensor_schema.py's 'openwrt' metrics.
        CREATE TABLE IF NOT EXISTS openwrt_readings (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            sensor_id       INTEGER NOT NULL,
            timestamp       TEXT NOT NULL,
            load_1m         REAL,
            mem_used_pct    REAL,
            uptime_s        REAL,
            wan_up          INTEGER,
            wan_rx_kbps     REAL,
            wan_tx_kbps     REAL,
            wan_ping_ms     REAL,
            halow_rx_kbps   REAL,
            halow_tx_kbps   REAL,
            halow_stations  INTEGER,
            halow_rssi_dbm  REAL,
            halow_noise_dbm REAL,
            halow_tx_mbps   REAL,
            halow_rx_mbps   REAL,
            halow_temp_c    REAL,
            dhcp_leases     INTEGER,
            conntrack_count INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_openwrt_sensor_time
            ON openwrt_readings(sensor_id, timestamp);
        CREATE INDEX IF NOT EXISTS idx_openwrt_time
            ON openwrt_readings(timestamp);

        -- Dahua NVR health (recording infrastructure as a sensor), ingested over
        -- MQTT like the other streams. Published by sensors/dahua_reader.py (one
        -- fleet process, node van-nvr). hdd_ok is a 0/1 enum from the storage
        -- State field; channels_video_loss counts channels the NVR flags as not
        -- delivering video (0 = all recording); clock_offset_s is the device's
        -- NTP drift — folded to the nearest whole hour, since getCurrentTime
        -- returns TZ-local time. An unreachable NVR is a dropped reading,
        -- not a row. Column set mirrors api/sensor_schema.py's 'nvr' metrics.
        CREATE TABLE IF NOT EXISTS nvr_readings (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            sensor_id           INTEGER NOT NULL,
            timestamp           TEXT NOT NULL,
            hdd_ok              INTEGER,
            hdd_err_partitions  INTEGER,
            hdd_temp_c          REAL,
            hdd_realloc_sectors INTEGER,
            hdd_power_on_h      INTEGER,
            channels_video_loss INTEGER,
            cpu_pct             REAL,
            mem_used_pct        REAL,
            clock_offset_s      REAL
        );
        CREATE INDEX IF NOT EXISTS idx_nvr_sensor_time
            ON nvr_readings(sensor_id, timestamp);
        CREATE INDEX IF NOT EXISTS idx_nvr_time
            ON nvr_readings(timestamp);

        -- Dahua camera health, one node per camera (van-cam-*), published by the
        -- same fleet process. online is a 0/1 enum — poll answered; a down camera
        -- still writes a row (online=0, other columns NULL) so outages chart.
        -- record_mode is the camera's RecordMode config enum (0 auto / 1 manual /
        -- 2 off). Column set mirrors api/sensor_schema.py's 'camera' metrics.
        CREATE TABLE IF NOT EXISTS camera_readings (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            sensor_id      INTEGER NOT NULL,
            timestamp      TEXT NOT NULL,
            online         INTEGER,
            cpu_pct        REAL,
            mem_used_pct   REAL,
            uptime_s       REAL,
            clock_offset_s REAL,
            record_mode    INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_camera_sensor_time
            ON camera_readings(sensor_id, timestamp);
        CREATE INDEX IF NOT EXISTS idx_camera_time
            ON camera_readings(timestamp);

        -- Dometic CFX3 fridge telemetry, ingested over MQTT like the other streams.
        -- Polled from the fridge's DDMP TCP server by sensors/fridge_reader.py (one
        -- row per ~60s snapshot) onto the canonical ms grid. comp0/comp1 are the
        -- dual-zone compartments (either can be fridge or freezer — the setpoint
        -- decides, hence generic zone naming); power_source and battery_protection
        -- are enums (INTEGER); the *_alert columns are the fridge's own alarm flags.
        -- An unreachable fridge is a dropped cycle + stream offline, not a row.
        -- Column set mirrors api/sensor_schema.py's 'fridge' metrics.
        CREATE TABLE IF NOT EXISTS fridge_readings (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            sensor_id          INTEGER NOT NULL,
            timestamp          TEXT NOT NULL,
            comp0_temp_c       REAL,
            comp1_temp_c       REAL,
            comp0_set_c        REAL,
            comp1_set_c        REAL,
            comp0_door_open    INTEGER,
            comp1_door_open    INTEGER,
            comp0_power        INTEGER,
            comp1_power        INTEGER,
            cooler_power       INTEGER,
            power_source       INTEGER,
            input_voltage_v    REAL,
            battery_protection INTEGER,
            temp_alert_cc      INTEGER,
            temp_alert_dcm     INTEGER,
            door_alert         INTEGER,
            voltage_alert      INTEGER,
            dc_current_a       REAL
        );
        CREATE INDEX IF NOT EXISTS idx_fridge_sensor_time
            ON fridge_readings(sensor_id, timestamp);
        CREATE INDEX IF NOT EXISTS idx_fridge_time
            ON fridge_readings(timestamp);

        -- The fridge's own DC power-usage history (7 buckets per span, decoded from
        -- the DDMP history topics), flattened by the reader to one row per bucket
        -- and UPSERTed by ingest via the HISTORY_TABLES spec (api/sensor_schema.py)
        -- — re-polling a window updates rows in place instead of appending
        -- near-duplicates. bucket_ts is the grid-snapped bucket start (canonical
        -- ms-UTC); the PK is exactly the read path (one fridge, span + time scans).
        CREATE TABLE IF NOT EXISTS fridge_history (
            sensor_id    INTEGER NOT NULL,
            span         TEXT NOT NULL,      -- 'hour' | 'day' | 'week'
            bucket_ts    TEXT NOT NULL,
            dc_current_a REAL,
            updated_at   TEXT NOT NULL,
            PRIMARY KEY (sensor_id, span, bucket_ts)
        ) WITHOUT ROWID;

        -- Rear multi-sensor ESPHome node (firmware/rear-sensors.yaml), ingested over MQTT like
        -- bme680 — one stream and one table per chip. sht45 is a second cabin temp/RH
        -- point; its dew_point_c/abs_humidity_gm3/heat_index_c are derived at ingest
        -- exactly like bme680's (common/humidity.py). bmp388 is barometric pressure
        -- plus the chip's own temperature. geiger: the node sends raw tube pulses
        -- (`counts` over the `window_s` seconds ending at `timestamp`); cpm and usv_h
        -- are derived at ingest (common/radiation.py), usv_h through an uncalibrated
        -- tube factor. Column sets mirror api/sensor_schema.py.
        CREATE TABLE IF NOT EXISTS sht45_readings (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            sensor_id        INTEGER NOT NULL,
            timestamp        TEXT NOT NULL,
            temp_c           REAL,
            humidity_pct     REAL,
            dew_point_c      REAL,
            abs_humidity_gm3 REAL,
            heat_index_c     REAL
        );
        CREATE INDEX IF NOT EXISTS idx_sht45_sensor_time
            ON sht45_readings(sensor_id, timestamp);
        CREATE INDEX IF NOT EXISTS idx_sht45_time
            ON sht45_readings(timestamp);

        CREATE TABLE IF NOT EXISTS bmp388_readings (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            sensor_id    INTEGER NOT NULL,
            timestamp    TEXT NOT NULL,
            pressure_hpa REAL,
            temp_c       REAL
        );
        CREATE INDEX IF NOT EXISTS idx_bmp388_sensor_time
            ON bmp388_readings(sensor_id, timestamp);
        CREATE INDEX IF NOT EXISTS idx_bmp388_time
            ON bmp388_readings(timestamp);

        CREATE TABLE IF NOT EXISTS geiger_readings (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            sensor_id INTEGER NOT NULL,
            timestamp TEXT NOT NULL,
            counts    INTEGER,
            window_s  REAL,
            cpm       REAL,
            usv_h     REAL
        );
        CREATE INDEX IF NOT EXISTS idx_geiger_sensor_time
            ON geiger_readings(sensor_id, timestamp);
        CREATE INDEX IF NOT EXISTS idx_geiger_time
            ON geiger_readings(timestamp);

        CREATE TABLE IF NOT EXISTS alarm_rules (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            sensor_id   INTEGER,
            metric      TEXT NOT NULL,
            min_value   REAL,
            max_value   REAL,
            hysteresis  REAL DEFAULT 0,
            enabled     INTEGER DEFAULT 1,
            name        TEXT
        );

        CREATE TABLE IF NOT EXISTS alarm_events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_id     INTEGER NOT NULL,
            state       TEXT NOT NULL,
            value       REAL,
            timestamp   TEXT NOT NULL
        );

        -- Processed tier: denoised/simplified points the frontend reads. Derived
        -- from raw gps_points by gps-processor; fully rebuildable (see
        -- .claude/modules/processor.md). kind='stop' rows carry dwell_start/dwell_end/radius.
        CREATE TABLE IF NOT EXISTS track_points (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp   TEXT NOT NULL,
            lat         REAL NOT NULL,
            lon         REAL NOT NULL,
            speed       REAL,
            altitude    REAL,
            track       REAL,
            kind        TEXT NOT NULL,
            n_raw       INTEGER NOT NULL,
            importance  REAL NOT NULL,
            accuracy    REAL,
            dwell_start TEXT,
            dwell_end   TEXT,
            radius      REAL,
            src_raw_id  INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_track_points_timestamp
            ON track_points(timestamp);
        CREATE INDEX IF NOT EXISTS idx_track_points_src_raw_id
            ON track_points(src_raw_id);

        -- Processor-emitted "interesting" events (stop_start/end, mode transitions,
        -- rate spikes, drift). Distinct from the user-curated annotations table;
        -- rebuildable like track_points.
        CREATE TABLE IF NOT EXISTS track_events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp   TEXT NOT NULL,
            end_time    TEXT,
            type        TEXT NOT NULL,
            magnitude   REAL,
            payload     TEXT,
            src_raw_id  INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_track_events_timestamp
            ON track_events(timestamp);
        CREATE INDEX IF NOT EXISTS idx_track_events_src_raw_id
            ON track_events(src_raw_id);

        -- SKY-sourced receiver telemetry (DOP + sat counts), written by the logger
        -- on its own ~5s throttle. Standalone — not joined into the position path.
        CREATE TABLE IF NOT EXISTS receiver_metadata (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp   TEXT NOT NULL,
            hdop        REAL,
            vdop        REAL,
            pdop        REAL,
            nsat_used   INTEGER,
            nsat_seen   INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_receiver_metadata_timestamp
            ON receiver_metadata(timestamp);

        -- Per-satellite SKY observations (GNSS Observatory tier), written by the
        -- logger on its own ~60s throttle. The receiver's own computed az/el per
        -- SV — the long-term record behind the live /skyplot. Only positioned
        -- sats (az+el present) are stored. Foundation for the sky/obstruction map
        -- and observed-orbit prediction. See .claude/modules/observatory.md.
        CREATE TABLE IF NOT EXISTS sat_observations (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp   TEXT NOT NULL,
            gnssid      INTEGER,
            svid        INTEGER,
            az          REAL,
            el          REAL,
            snr         REAL,
            used        INTEGER,
            health      INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_sat_observations_sv
            ON sat_observations(gnssid, svid, timestamp);
        CREATE INDEX IF NOT EXISTS idx_sat_observations_timestamp
            ON sat_observations(timestamp);

        -- gps-processor cursor (e.g. last_committed_raw_id) + any future scalar state.
        CREATE TABLE IF NOT EXISTS processing_state (
            key   TEXT PRIMARY KEY,
            value TEXT
        );

        -- Radio RX transmission log — written by the radio-recorder daemon
        -- (VOX-gated capture off the Digirig; .claude/modules/radio.md R8).
        -- freq_hz/mode/dcd_main are a rigctld snapshot at gate-open and read the
        -- ACTIVE MAIN BAND only, while the audio is SP1's A+B mix — dcd_main
        -- marks that tag's confidence (a sub-band signal may carry a wrong freq
        -- tag). No band column: get-VFO is unsupported, which band is Main is
        -- unreadable. lat/lon snap from the latest raw fix, NULL when stale.
        -- audio_path is relative to the audio dir and NULLed by the retention
        -- pruner — the row outlives its audio. waveform is a fixed-N JSON int
        -- array (0..255 bar heights, absolute dBFS window) derived at record
        -- time from the per-block peaks, so it survives the audio prune. is_tx=1
        -- marks an operator transmission (the console's clean-source log row, R11);
        -- 0 (the default) is a received capture. freq_b_hz is the second band of a
        -- cross-band Repeater-Mode transmission (CI-V can't be read in that mode, so
        -- freq_hz/freq_b_hz are inferred from the frozen last-online read + the
        -- staged pair) — NULL for a normal single-band row; when set, the TX went
        -- out on both freqs at once. Fresh-init DDL only — the live table gets each
        -- new column by hand (`ALTER TABLE ... ADD COLUMN is_tx INTEGER NOT NULL
        -- DEFAULT 0`, `... ADD COLUMN freq_b_hz INTEGER`); the DEFAULT backfills.
        CREATE TABLE IF NOT EXISTS radio_transmissions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            started_utc TEXT NOT NULL,
            ended_utc   TEXT NOT NULL,
            duration_s  REAL NOT NULL,
            freq_hz     INTEGER,
            mode        TEXT,
            dcd_main    INTEGER,
            peak_dbfs   REAL,
            rms_dbfs    REAL,
            audio_path  TEXT,
            lat         REAL,
            lon         REAL,
            waveform    TEXT,
            is_tx       INTEGER NOT NULL DEFAULT 0,
            freq_b_hz   INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_radio_transmissions_started
            ON radio_transmissions(started_utc);

        -- One-row store (id=1) of the last-known rig frequency, shared across the
        -- web app and the recorder process so a Repeater-Mode capture/transmission
        -- (CI-V unreadable) can be tagged from the frozen last-online read + the
        -- last staged cross-band pair. See radio/freqstate.py.
        CREATE TABLE IF NOT EXISTS radio_freq_state (
            id              INTEGER PRIMARY KEY CHECK (id = 1),
            last_freq_hz    INTEGER,
            last_mode       TEXT,
            staged_main_hz  INTEGER,
            staged_other_hz INTEGER
        );

        -- Drone telemetry tier — aerial GPS tracks extracted from DJI footage by
        -- tools/import_drone.py (offline batch import, NOT the live MQTT path).
        -- One row per clip; canonical ms-UTC puts drone points on the same time
        -- axis as gps_points. Rebuildable from the source media (see
        -- .claude/modules/drone.md). media_path is the canonical rex-nas path, NULL when a
        -- flight is first imported from an SD card and backfilled by the NAS scan.
        CREATE TABLE IF NOT EXISTS drone_flights (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            model         TEXT NOT NULL,
            model_code    TEXT NOT NULL,
            first_fix_utc TEXT NOT NULL,
            last_fix_utc  TEXT NOT NULL,
            media_path    TEXT,
            source_name   TEXT,
            n_points      INTEGER NOT NULL,
            min_lat       REAL NOT NULL,
            min_lon       REAL NOT NULL,
            max_lat       REAL NOT NULL,
            max_lon       REAL NOT NULL,
            imported_at   TEXT NOT NULL
        );
        -- Natural key: no model exposes a serial, so dedup on the
        -- model code + the first valid fix's ms-UTC. Idempotent re-import and
        -- SD-now/NAS-later convergence both rely on this.
        CREATE UNIQUE INDEX IF NOT EXISTS idx_drone_flights_natural_key
            ON drone_flights(model_code, first_fix_utc);

        CREATE TABLE IF NOT EXISTS drone_track_points (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            flight_id   INTEGER NOT NULL,
            timestamp   TEXT NOT NULL,
            lat         REAL NOT NULL,
            lon         REAL NOT NULL,
            abs_alt     REAL,
            importance  REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_drone_track_points_flight
            ON drone_track_points(flight_id);
        CREATE INDEX IF NOT EXISTS idx_drone_track_points_timestamp
            ON drone_track_points(timestamp);

        -- Phone location-history tier — the user's Google Timeline export,
        -- imported by tools/import_phone_timeline.py (see .claude/modules/phone.md).
        -- Derived and fully rebuildable from the export (full-replace each run);
        -- canonical ms-UTC puts phone points on the same axis as gps_points.
        -- phone_paths is one contiguous breadcrumb segment (a Timeline
        -- timelinePath); the semantic layer (visits/activities) is kept out of the
        -- user-curated annotations table on purpose.
        CREATE TABLE IF NOT EXISTS phone_paths (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            start_time  TEXT NOT NULL,
            end_time    TEXT NOT NULL,
            n_points    INTEGER NOT NULL,
            min_lat     REAL NOT NULL,
            min_lon     REAL NOT NULL,
            max_lat     REAL NOT NULL,
            max_lon     REAL NOT NULL,
            imported_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_phone_paths_start_time
            ON phone_paths(start_time);

        CREATE TABLE IF NOT EXISTS phone_track_points (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            path_id       INTEGER NOT NULL,
            timestamp     TEXT NOT NULL,
            lat           REAL NOT NULL,
            lon           REAL NOT NULL,
            importance    REAL NOT NULL,
            -- Mode of the activity segment covering this point's time (driving/
            -- walking/…), for color-by-mode rendering; NULL between labeled trips.
            activity_type TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_phone_track_points_path
            ON phone_track_points(path_id);
        CREATE INDEX IF NOT EXISTS idx_phone_track_points_timestamp
            ON phone_track_points(timestamp);

        CREATE TABLE IF NOT EXISTS phone_visits (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            start_time    TEXT NOT NULL,
            end_time      TEXT NOT NULL,
            lat           REAL NOT NULL,
            lon           REAL NOT NULL,
            place_id      TEXT,
            semantic_type TEXT,
            probability   REAL
        );
        CREATE INDEX IF NOT EXISTS idx_phone_visits_start_time
            ON phone_visits(start_time);

        CREATE TABLE IF NOT EXISTS phone_activities (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            start_time    TEXT NOT NULL,
            end_time      TEXT NOT NULL,
            start_lat     REAL NOT NULL,
            start_lon     REAL NOT NULL,
            end_lat       REAL NOT NULL,
            end_lon       REAL NOT NULL,
            distance_m    REAL,
            activity_type TEXT,
            probability   REAL
        );
        CREATE INDEX IF NOT EXISTS idx_phone_activities_start_time
            ON phone_activities(start_time);

        -- OwnTracks live-phone tier — continuous self-hosted phone positions,
        -- appended by tools/sync_owntracks.py pulling the OwnTracks Recorder on
        -- rex-nas (see plans/phone-tracking-plan.md). Fully rebuildable: the
        -- Recorder's /store is the source of truth. Deliberately separate from
        -- the Timeline phone_* tier above — different source, different
        -- lifecycle (append-only vs. full-replace). velocity is km/h and
        -- battery is % as OwnTracks reports them; timestamp is canonical
        -- ms-UTC on the shared axis (OwnTracks tst is whole seconds → .000).
        CREATE TABLE IF NOT EXISTS owntracks_points (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            user      TEXT NOT NULL,
            device    TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            lat       REAL NOT NULL,
            lon       REAL NOT NULL,
            accuracy  REAL,
            altitude  REAL,
            velocity  REAL,
            battery   REAL,
            synced_at TEXT NOT NULL
        );
        -- Idempotent sync key: windowed re-pulls INSERT OR IGNORE against this.
        CREATE UNIQUE INDEX IF NOT EXISTS idx_owntracks_points_device_time
            ON owntracks_points(device, timestamp);
        CREATE INDEX IF NOT EXISTS idx_owntracks_points_timestamp
            ON owntracks_points(timestamp);

        -- Mesh tier — Meshtastic traffic heard by the van's node, written only
        -- by the mesh-listener daemon (mesh/listener.py) over the node's TCP
        -- API (see plans/meshtastic-platform-plan.md). Its own entity tier,
        -- never joined into the van's position path. mesh_nodes is the
        -- registry: one row per node with its latest state embedded, re-seeded
        -- from the node's own DB on every connect (first_heard_utc and the two
        -- time series below are the only parts that are not rebuildable).
        -- battery_level is Meshtastic's raw value (101 = externally powered).
        -- last_heard_utc is when the node heard the sender (the node's clock;
        -- the Pi's when a packet carries none); it and the last_* position
        -- only ever move forward.
        CREATE TABLE IF NOT EXISTS mesh_nodes (
            node_num          INTEGER PRIMARY KEY,
            node_id           TEXT,
            long_name         TEXT,
            short_name        TEXT,
            hw_model          TEXT,
            role              TEXT,
            public_key        TEXT,
            hops_away         INTEGER,
            snr               REAL,
            battery_level     INTEGER,
            voltage           REAL,
            channel_util      REAL,
            air_util_tx       REAL,
            uptime_s          INTEGER,
            last_lat          REAL,
            last_lon          REAL,
            last_alt          REAL,
            last_position_utc TEXT,
            first_heard_utc   TEXT NOT NULL,
            last_heard_utc    TEXT,
            is_self           INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_mesh_nodes_last_heard
            ON mesh_nodes(last_heard_utc);

        -- Position time series from live packets only (the seed feeds the
        -- registry, not this table). timestamp is the sender's fix time when it
        -- sent a plausible one, else when the node heard it. A repeat of the
        -- node's previous lat/lon is not stored — fixed and precision-truncated
        -- nodes rebroadcast the same point indefinitely. precision_bits is the
        -- channel's position precision (32 = full, 13 ≈ km on public LongFast).
        CREATE TABLE IF NOT EXISTS mesh_positions (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            node_num       INTEGER NOT NULL,
            timestamp      TEXT NOT NULL,
            lat            REAL NOT NULL,
            lon            REAL NOT NULL,
            altitude       REAL,
            precision_bits INTEGER,
            source         TEXT NOT NULL,
            snr            REAL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_mesh_positions_node_time
            ON mesh_positions(node_num, timestamp);
        CREATE INDEX IF NOT EXISTS idx_mesh_positions_timestamp
            ON mesh_positions(timestamp);

        -- Text messages. direction is 'rx' (heard) or 'tx' (ours); status is
        -- NULL for rx. packet_id is the mesh packet id, the rx dedup key.
        CREATE TABLE IF NOT EXISTS mesh_messages (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            packet_id INTEGER,
            from_num  INTEGER NOT NULL,
            to_num    INTEGER NOT NULL,
            channel   INTEGER NOT NULL DEFAULT 0,
            text      TEXT NOT NULL,
            snr       REAL,
            rssi      INTEGER,
            hops_away INTEGER,
            direction TEXT NOT NULL,
            status    TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_mesh_messages_packet
            ON mesh_messages(from_num, packet_id);
        CREATE INDEX IF NOT EXISTS idx_mesh_messages_timestamp
            ON mesh_messages(timestamp);

        -- Offline-data update runs (plans/data-update-plan.md): history +
        -- single-flight bookkeeping written only by the detached runner
        -- (updater/run.py); Flask reads. Never a freshness source — freshness
        -- is always derived from the data itself (updater/probes.py). An open
        -- row (finished IS NULL) whose pid is dead reads as failed.
        CREATE TABLE IF NOT EXISTS update_runs (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            chunk     TEXT NOT NULL,
            started   TEXT NOT NULL,
            finished  TEXT,
            status    TEXT NOT NULL,
            exit_code INTEGER,
            pid       INTEGER NOT NULL,
            log_path  TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_update_runs_chunk
            ON update_runs(chunk, id);
    """)
    conn.commit()
    # The places tier lives in the ATTACHed sidecar, so its schema only applies
    # to connections that have one — every get_connection() caller. Bare
    # connections (tests, ad-hoc scripts) get the main schema only.
    schemas = {row[1] for row in conn.execute('PRAGMA database_list')}
    if 'places_db' in schemas:
        _init_places_schema(conn)


def _init_places_schema(conn: sqlite3.Connection) -> None:
    """Create the places tier's tables in the ATTACHed sidecar.

    The tier lives in its own file (see :func:`places_db_path`): millions of
    rebuildable-from-public-download POI rows must not inflate gps_history.db
    or its 6-hourly backup snapshot. Everything here is full-replace per
    source on import — nothing in the sidecar needs backup.
    """
    conn.executescript("""
        -- Places tier — the app's general POI substrate (NPS + RIDB + the broad
        -- OSM extract + GNIS names), synced by tools/import_places.py while
        -- online, browsed offline. One
        -- unified table across sources/kinds: columns carry only what queries
        -- filter or sort on; display-only structure (tour stops, hours, amenities,
        -- fees) rides in the details JSON. lat/lon nullable — rows without a
        -- resolvable coordinate simply never match a bbox. See
        -- .claude/modules/places.md.
        CREATE TABLE IF NOT EXISTS places_db.places (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            source      TEXT NOT NULL,
            source_kind TEXT NOT NULL,
            source_id   TEXT NOT NULL,
            park_code   TEXT,
            name        TEXT NOT NULL,
            lat         REAL,
            lon         REAL,
            summary     TEXT,
            details     TEXT NOT NULL,
            synced_at   TEXT NOT NULL,
            category    TEXT,
            rank        INTEGER,
            population  INTEGER
        );
        CREATE UNIQUE INDEX IF NOT EXISTS places_db.idx_places_source_key
            ON places(source, source_id);
        CREATE INDEX IF NOT EXISTS places_db.idx_places_latlon
            ON places(lat, lon);
        CREATE INDEX IF NOT EXISTS places_db.idx_places_kind
            ON places(source_kind);

        -- Search index over the browse/search text (name + the ~40-char summary
        -- teaser + category/kind terms). External content: rows live only in
        -- places; the importer rebuilds the index after every import/merge
        -- (writes to the tier are bulk-only, so there are no sync triggers).
        -- FTS5 matching is token-PREFIX ('creek' matches 'Clear Creek Trail';
        -- 'lear' does not match 'Clear') — the intended search contract.
        CREATE VIRTUAL TABLE IF NOT EXISTS places_db.places_fts USING fts5(
            name, summary, category, source_kind,
            content='places', content_rowid='id'
        );

        -- Scheduled park events (ranger programs, guided walks). Kept out of
        -- places: an event is a schedule, not a place. place_event_dates is the
        -- source's pre-expanded occurrence list — one row per date × time window,
        -- park-local calendar dates as published (NOT the ms-UTC axis), so
        -- "what's on this week" is one indexed range query.
        CREATE TABLE IF NOT EXISTS places_db.place_events (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            source            TEXT NOT NULL,
            source_id         TEXT NOT NULL,
            park_code         TEXT,
            name              TEXT NOT NULL,
            lat               REAL,
            lon               REAL,
            location_text     TEXT,
            is_free           INTEGER,
            needs_reservation INTEGER,
            details           TEXT NOT NULL,
            synced_at         TEXT NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS places_db.idx_place_events_source_key
            ON place_events(source, source_id);

        CREATE TABLE IF NOT EXISTS places_db.place_event_dates (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id   INTEGER NOT NULL,
            date       TEXT NOT NULL,
            time_start TEXT,
            time_end   TEXT
        );
        CREATE INDEX IF NOT EXISTS places_db.idx_place_event_dates_date
            ON place_event_dates(date, event_id);
        CREATE INDEX IF NOT EXISTS places_db.idx_place_event_dates_event
            ON place_event_dates(event_id);

        -- Wikipedia summary cache: offline blurb + thumbnail for wiki-tagged
        -- places. Keyed by the wiki id (place_wiki_key), NOT places.id — every
        -- source merge is a full-replace, so a places-keyed cache would orphan
        -- on each one; the detail read resolves place → key from its tags at
        -- read time instead. Built off-Pi by tools/fetch_wikipedia.py, merged
        -- by tools/import_places.py --wiki-db.
        CREATE TABLE IF NOT EXISTS places_db.place_wiki (
            wiki_key   TEXT PRIMARY KEY,
            title      TEXT NOT NULL,
            lang       TEXT NOT NULL,
            extract    TEXT NOT NULL,
            page_url   TEXT,
            thumb      BLOB,
            thumb_mime TEXT,
            fetched_at TEXT NOT NULL
        );

        -- The freshness probe (updater/probes.py) reads max(fetched_at); without
        -- an index that is a full-table scan that walks every thumbnail's
        -- overflow chain (~GBs), with it an O(1) seek.
        CREATE INDEX IF NOT EXISTS places_db.idx_place_wiki_fetched
            ON place_wiki(fetched_at);

        -- Area statistics (income, home value, crime) for the Drive HUD's
        -- current-town readout. Stats belong to a *region* — a Census unit
        -- keyed by region_id() ('place:0803455', 'county:08065', …) — not to a
        -- town: the sources publish against different, overlapping units, and
        -- a region's parent link turns that overlap into one chain a read
        -- walks upward until a value exists. parent is a link, not a fixed
        -- level order, because the order inverts (a New York borough is a
        -- county inside a place). metro_id is a side link, never a parent: a
        -- metro spans states (New York's covers NY, NJ and PA), so it cannot
        -- sit in a chain that must still reach each town's own state.
        -- Full-replace on import; small tables only — nothing here adds a
        -- column or index to places.
        CREATE TABLE IF NOT EXISTS places_db.regions (
            region_id TEXT PRIMARY KEY,
            kind      TEXT NOT NULL,
            name      TEXT NOT NULL,
            parent_id TEXT,
            metro_id  TEXT
        ) WITHOUT ROWID;

        -- One value per region × metric × source: a metric can have several
        -- sources at one region (home value: Zillow, then ACS), and the read
        -- prefers them in order before moving to the parent. period is the
        -- span the source states ('2020-2024', '2026-10'), display-only.
        CREATE TABLE IF NOT EXISTS places_db.region_stats (
            region_id TEXT NOT NULL,
            metric    TEXT NOT NULL,
            source    TEXT NOT NULL,
            value     REAL NOT NULL,
            period    TEXT NOT NULL,
            synced_at TEXT NOT NULL,
            PRIMARY KEY (region_id, metric, source)
        ) WITHOUT ROWID;

        -- A region's metric over time — one value per period (a calendar year
        -- for the crime history). The current figure stays in region_stats;
        -- this is the trail behind it, replaced per source like it.
        CREATE TABLE IF NOT EXISTS places_db.region_series (
            region_id TEXT NOT NULL,
            metric    TEXT NOT NULL,
            source    TEXT NOT NULL,
            period    TEXT NOT NULL,
            value     REAL NOT NULL,
            PRIMARY KEY (region_id, metric, source, period)
        ) WITHOUT ROWID;

        -- A settlement's starting region, keyed by the GeoNames id
        -- (places.source_id where source = 'geonames'), NOT places.id — the
        -- GeoNames slice is full-replaced on import, so row ids do not last.
        CREATE TABLE IF NOT EXISTS places_db.town_regions (
            source_id TEXT PRIMARY KEY,
            region_id TEXT NOT NULL
        ) WITHOUT ROWID;
    """)
    conn.commit()
    # Rank-gated viewport reads (the map pin gate, the browse default) would
    # otherwise scan idx_places_latlon's whole NA latitude band and discard
    # ~everything by rank (seconds at 10.7M rows); a partial index per gate
    # tier makes it milliseconds. No r4: rank<=4 reads only happen at z14+,
    # where the bbox lat band is tiny. A bound `rank <= ?` still plans onto
    # these — SQLite considers bound parameter values when testing
    # partial-index usability.
    conn.executescript("""
        CREATE INDEX IF NOT EXISTS places_db.idx_places_latlon_r1
            ON places(lat, lon) WHERE rank <= 1;
        CREATE INDEX IF NOT EXISTS places_db.idx_places_latlon_r2
            ON places(lat, lon) WHERE rank <= 2;
        CREATE INDEX IF NOT EXISTS places_db.idx_places_latlon_r3
            ON places(lat, lon) WHERE rank <= 3;

        -- Non-bbox rank-gated browse (the Places view with no fix / Everywhere
        -- mode) orders by plain (rank, name); this covering index serves the
        -- top-N directly — sorting the whole ≤3 tier (3.8M rows) took ~45 s on
        -- the Pi. The route only emits index-friendly ordering when there is
        -- no bbox, so bbox'd reads can never plan onto this instead of the
        -- latlon partials (see list_places).
        CREATE INDEX IF NOT EXISTS places_db.idx_places_rank_name
            ON places(rank, name) WHERE rank <= 3;
    """)
    conn.commit()
    _ensure_places_population(conn)


def _ensure_places_population(conn: sqlite3.Connection) -> None:
    """Add the ``population`` column + its partial index to a pre-existing sidecar.

    ``population`` is a real column rather than a ``details`` key because the
    Drive compass's nearby-towns read filters and sorts on it; a JSON extract
    over the ~11M-row table has no index to lean on. Only the GeoNames slice
    (``tools/import_places.py --geonames-zip``) sets it, so the partial index
    is ~100k rows — the compass bbox read plans onto it instead of the
    rank-gated latlon partials. The fresh-init DDL already carries the column;
    this is the in-place migration for sidecars created before it existed.

    Args:
        conn: An open connection with the sidecar attached.
    """
    columns = {row[1] for row in conn.execute('PRAGMA places_db.table_info(places)')}
    if 'population' not in columns:
        conn.execute('ALTER TABLE places_db.places ADD COLUMN population INTEGER')
    conn.execute(
        'CREATE INDEX IF NOT EXISTS places_db.idx_places_population '
        'ON places(lat, lon) WHERE population IS NOT NULL'
    )
    conn.commit()


def place_wiki_key(details: Mapping[str, Any]) -> str | None:
    """Resolve a place's Wikipedia join key from its source tags.

    OSM rows carry ``wikidata`` (a QID) and/or ``wikipedia`` (``lang:Title``)
    tags in their raw-tag details; the QID wins (stable across article
    renames), a bare title without a language prefix assumes English, and
    multi-values take their first entry. The same function builds keys in
    ``tools/fetch_wikipedia.py`` and resolves them in the detail read, so the
    two sides cannot drift.

    Args:
        details: The place's parsed ``details`` JSON.

    Returns:
        The ``place_wiki.wiki_key`` (``'Q42'`` or ``'en:Title'``), or None.
    """
    qid = details.get('wikidata')
    if isinstance(qid, str) and qid.strip():
        return qid.strip().split(';', 1)[0].strip().upper()
    tag = details.get('wikipedia')
    if not isinstance(tag, str) or not tag.strip():
        return None
    text = tag.strip().split(';', 1)[0].strip()
    if text.lower().startswith(('http://', 'https://')):
        return None  # malformed tag (URLs belong in website=); rare, skip
    lang, sep, title = text.partition(':')
    if not sep:
        lang, title = 'en', text
    lang, title = lang.strip().lower(), title.strip().replace('_', ' ')
    if not lang or not title:
        return None
    return f'{lang}:{title}'


#: Region kinds, smallest first. ``cousub`` is a Census county subdivision
#: that is a working government — a township or New England town, which the
#: Census does not file as a place. ``us`` is the single root.
REGION_KINDS: tuple[str, ...] = ('place', 'cousub', 'county', 'metro', 'state', 'us')
#: The root region's id — the national row every chain ends at.
US_REGION_ID = 'us'
#: Area metrics and, for each, its sources in read-preference order. A read
#: takes the first source that has a value at a region before moving to the
#: region's parent (home value: Zillow's current figure, else the lagged,
#: owner-estimated ACS median); the crime metrics are offenses per 100,000
#: residents per year, which a reader turns into a multiple of the ``us`` row;
#: ``lodging_mNN`` is the federal lodging per diem for calendar month NN —
#: set per county, with the standard rate on the ``us`` row; ``students`` is
#: college enrolment in the town).
REGION_METRIC_SOURCES: dict[str, tuple[str, ...]] = {
    'income': ('acs',),
    'home_value': ('zillow', 'acs'),
    'violent_crime': ('fbi',),
    'property_crime': ('fbi',),
    'students': ('scorecard',),
    **{f'lodging_m{month:02d}': ('gsa',) for month in range(1, 13)},
}
#: Longest parent chain a read follows; real chains are at most six deep
#: (borough → city → metro → state → US), so this only bounds a bad import.
REGION_CHAIN_MAX = 8


def region_id(kind: str, code: str = '') -> str:
    """Build a ``regions.region_id`` from a kind and its Census code.

    Census codes are only unique within a kind (a 5-digit county FIPS and a
    5-digit metro code collide), so the key carries the kind. The importer
    builds keys and the reads resolve them through this one function.

    Args:
        kind: One of :data:`REGION_KINDS`.
        code: The Census code within that kind (place or county-subdivision
            GEOID, county FIPS, CBSA code, state FIPS); ignored for ``us``.

    Returns:
        ``'<kind>:<code>'``, or :data:`US_REGION_ID` for the root.

    Raises:
        ValueError: For an unknown kind, or a non-root kind without a code.
    """
    if kind not in REGION_KINDS:
        raise ValueError(f'unknown region kind: {kind}')
    if kind == 'us':
        return US_REGION_ID
    if not code.strip():
        raise ValueError(f'region kind {kind} needs a code')
    return f'{kind}:{code.strip()}'


def region_chain(conn: sqlite3.Connection, start_id: str) -> list[sqlite3.Row]:
    """Read a region and its ancestors, nearest first.

    Follows ``parent_id`` from ``start_id`` to the root. The walk stops at a
    missing parent and after :data:`REGION_CHAIN_MAX` rows, so a cyclic or
    dangling link from a bad import cannot loop or raise.

    Args:
        conn: An open connection with the sidecar attached.
        start_id: The ``region_id`` to start from (a town's ``town_regions``
            entry).

    Returns:
        ``regions`` rows (``region_id``, ``kind``, ``name``, ``parent_id``,
        ``metro_id``) from ``start_id`` upward; empty when ``start_id`` is
        unknown. Metros are not in the chain — ``metro_id`` on a row names
        the metro that region belongs to.
    """
    rows: list[sqlite3.Row] = conn.execute(
        """
        WITH RECURSIVE chain(region_id, kind, name, parent_id, metro_id, depth) AS (
            SELECT region_id, kind, name, parent_id, metro_id, 0
            FROM places_db.regions WHERE region_id = ?
            UNION ALL
            SELECT r.region_id, r.kind, r.name, r.parent_id, r.metro_id, c.depth + 1
            FROM places_db.regions AS r JOIN chain AS c ON r.region_id = c.parent_id
            WHERE c.depth + 1 < ?
        )
        SELECT region_id, kind, name, parent_id, metro_id FROM chain ORDER BY depth
        """,
        (start_id, REGION_CHAIN_MAX),
    ).fetchall()
    return rows


#: Federal-source kind → (category, rank), the same axes the OSM taxonomy
#: (tools/build_osm_pois.py TAXONOMY) assigns, so one category filter and one
#: rank×zoom pin gate governs every source. Stamped by tools/import_places.py
#: on every NPS/RIDB sync; unknown future kinds import with NULLs (never pinned
#: by a rank gate) until mapped here.
PLACES_KIND_RANKS: dict[str, tuple[str, int]] = {
    'park': ('park', 1),
    'recarea': ('park', 2),
    'campground': ('camping', 2),
    'visitorcenter': ('attraction', 2),
    'thingstodo': ('attraction', 3),
    'tour': ('attraction', 3),
    'facility': ('outdoors', 3),
    'permit': ('outdoors', 4),
    'site': ('historic', 4),
}
