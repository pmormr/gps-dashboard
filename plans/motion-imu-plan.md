# Motion / IMU Plan

## Context

The app logs GPS and (now) environmental sensors. This effort adds a third sensing
domain: **vehicle motion** — heading, tilt/orientation, and high-rate **vibration for
road-quality estimation** — from a single 9-DOF IMU (**InvenSense ICM-20948**:
accel + gyro + magnetometer) on a chassis-mounted ESP32 node.

Two motivations, one part:

- **Heading while parked.** GPS already gives true heading via `track`
  (course-over-ground), but COG is undefined at standstill and very low speed —
  exactly when the skyplot van glyph falls back to the observer dot. A magnetometer
  fills that gap.
- **Road quality.** A high-rate accelerometer judges ride roughness, correlated to
  GPS position and speed — a "how rough was this road" layer over the route.

The defining design fact: this introduces **two data-rate classes**. Heading/tilt are
human-rate (1 Hz, fits the existing sensor platform unchanged). Vibration lives in
**0.5–80 Hz** (ISO 2631 whole-body), so the accelerometer must be *sampled* at
≥160 Hz — realistically 200–500 Hz, triaxial. Raw vibration is never stored or
transported; features are **extracted at the edge** and published at ~1 Hz. This is
the same instinct the codebase already has (motion-gated logger, derived sparse
processed tier, size-aware decimation): high-rate raw at the edge → derived low-rate
features into the DB → correlated with GPS.

Treat this doc as the durable, living plan — check items off as they land, record
decisions inline.

---

## Confirmed decisions

| # | Decision | Choice | Rationale |
|---|----------|--------|-----------|
| 1 | Sensor | **ICM-20948** (9-DOF, single chip) | One part covers heading, tilt, g-events, and high-rate vibration. Ordered. |
| 2 | Fusion | **DIY** (no onboard absolute-orientation engine like the BNO0xx) | The ICM-20948's DMP can emit a 9-axis fusion quaternion (SparkFun driver exposes it); alternative is a software filter (Madgwick/Mahony) on raw. Vibration reads **raw high-rate accel** regardless, bypassing the DMP. |
| 3 | Interface | **SPI** (not I2C) | Up to 7 MHz gives FIFO-drain headroom at 500 Hz × 9-DOF. I2C @ 400 kHz can do it but is tight. Breakouts expose both. |
| 4 | Transport / data model | **Reuse the MQTT sensor platform** — new `<type>`(s) under `sensors/<node>/…`, ingested into a new per-type table | The slow channel is just another sensor type; the wildcard `sensors/#` auto-registers it. No new transport. |
| 5 | Rate split | **Edge feature-extraction; publish ~1 Hz** | Raw 200–500 Hz triaxial as per-sample MQTT/SQLite rows melts the pipeline (~gigabytes/day). Store features, not samples. |
| 6 | Heading calibration | **Auto-calibrate magnetic heading against GPS `track` while moving** | A van is a steel box — severe hard/soft-iron + dynamic (alternator/load) distortion. GPS COG is free ground truth above a speed threshold; coast on the learned offset while parked. Sidesteps most manual calibration. |

---

## Open decisions (deferred — refine when we continue)

| # | Decision | Options | Notes |
|---|----------|---------|-------|
| A | **MCU board** | ESP32-**S3** vs start on a spare **C6** and defer | C6 (single-core RISC-V) is fine for bring-up, the slow heading channel, and **RMS/VDV** vibration features. **S3** (Xtensa + ESP-DSP) earns its keep only for the **FFT band-energy** path. Lean: start on a C6, decide S3 when/if we hit FFT. |
| B | **Primary vibration goal** | Live roughness **map layer** vs raw **event captures** | Map layer steers Phases 4–5 (processor + render); event captures steer Phase 3 (snippets). Not exclusive — which leads. |

---

## Working list (resumed 2026-12-01)

Scope change on resume: the node may also carry an **SHT45**, a **BMP388**, and the
**GGreg20_V3 Geiger counter** (all in hand). Nothing below is decided until checked.

- [x] **W1 — Hardware in hand + mounting.** One node. MCU is a **Seeed XIAO ESP32-C3**
      (rev v0.4, 4 MB flash, single-core RISC-V, no FPU; probed over USB 2026-12-01,
      still on Seeed's factory hello firmware) — proposed answer to open decision A.
      Breakout is the **Adafruit ICM-20948**. Breadboarded now; rigid chassis mount in the
      rear near the power system once firmware is proven. SHT45 = a second cabin point.
      **Open risk:** high-current DC cabling near the magnetometer is a load-dependent
      field, which the GPS-`track` auto-cal (a constant-offset model) cannot learn away —
      settle IMU placement before the permanent mount.
- [x] **Bench bus check (2026-12-01).** IMU + SHT45 + BMP388 daisy-chained on STEMMA QT
      to XIAO D4/D5 (GPIO6/7), 400 kHz. Scan: `0x44` SHT45, `0x69` ICM-20948
      (WHO_AM_I `0xEA`), `0x77` BMP388 (chip id `0x50`). Stock ESPHome `sht4x` +
      `bmp3xx_i2c` read sane, mutually consistent values. ESPHome 2026.11.1 / ESP-IDF
      5.5.6 builds for `seeed_xiao_esp32c3`. Geiger not wired yet.
- [x] **W2 — Firmware architecture.** **ESPHome (esp-idf framework) + our own external
      component**, `firmware/components/icm20948/` — supersedes the bare-ESP-IDF note.
      ESPHome 2026.11.1 has no ICM-20948 component; the one third-party attempt is an
      abandoned stub. The component is a standalone `PollingComponent`, deliberately not
      a subclass of ESPHome's new `motion` platform base: its `MotionData` carries no
      magnetometer yet ("TODO - compass"). Bench stage landed 2026-12-01: accel + gyro +
      AK09916 (read through the chip's aux I2C master, so the path survives a move to
      SPI) logged as one burst-read sample. Bench values at rest: |a| 1.016 g, gyro bias
      under 1.1 dps, uncalibrated |B| ~32 µT / dip ~60°, with the field pointing down in
      the chip frame — the magnetometer Z flip is confirmed; the X/Y directions and the
      Y flip still need a hands-on orientation check, and hard-iron calibration is open.
- [x] **W3 — Firmware location.** `firmware/` in this repo (follows from W2).
- [x] **W4 — Stream shape.** **One stream + table per chip**, node `rear`:
      `sensors/rear/{sht45,bmp388,geiger}` (`imu` joins later). Landed locally
      2026-12-15, **not yet flashed or deployed**: tables + spec entries, ingest
      enrichers (sht45 reuses the bme680 humidity derivation; geiger sends
      `counts` + `window_s` and ingest derives `cpm` / `usv_h`,
      `common/radiation.py`), frontend section labels, and
      `firmware/rear-sensors.yaml`. The firmware compiles against placeholder
      secrets; its MQTT publish path has not run against a broker.
- [x] **Permanent wiring (2026-12-15).** In a prototype case: I2C chain on D4/D5
      (GPIO6/7); Geiger pulse on **D3 (GPIO5)** — not D1 as first planned, found by a
      pin scan. The module's ~0.7 V low level registers cleanly on the C3. Five-minute
      background count: 107 pulses = 21 cpm. Free for a later SPI move: D1, D2, D8–D10.
- [ ] **W8 — Flash + deploy the rear node.** Needs `firmware/secrets.yaml` on the dev
      machine (absent 2026-12-15), then a USB flash, a `git push all main` for the
      schema, and an end-to-end check that rows land. Fold into sensors.md / CLAUDE.md
      only once live.
- [ ] **W9 — Node-level status (flagged, not discussed).** An MQTT client has one
      will, so a multi-stream ESPHome node can mark only one stream offline; the rest
      go online-but-stale. Options: accept it, or teach the taxonomy a node-level
      status topic that ingest fans out to every stream of the node.
- [ ] **W5 — Bring-up order.** Phase 0/1 sequencing across the IMU and the add-on
      sensors.
- [ ] **W7 — Revisit decision 3 (SPI).** Bench bring-up is on **I2C via the STEMMA QT
      cable** (XIAO D4/D5 = GPIO6/7). Throughput is not the constraint (accel-only FIFO
      at 562 Hz ≈ 3.4 kB/s). The real one: the C3 has a single I2C controller, so a
      FIFO-drain task would share its bus with the SHT45/BMP388 that ESPHome polls from
      the main loop. Decide at the vibration phase: move the IMU to SPI, or stay on
      I2C and drain the FIFO from the main loop at a lower ODR.
- [ ] **W6 — Doc folds.** Open decisions A/B above; `sensor-ideas.md` (Geiger graduates,
      SHT45/BMP388 unlisted); CLAUDE.md's plan list omits `data-update`, `drive-hud`,
      `voice-memos`.

---

## Constraints carried from the project

- **Offline-first.** New node talks only to the local broker and NTP-syncs off the
  Pi (stratum-1 GPS+PPS), same as the cabin BME680 node. Building the firmware is an
  online prep step; runtime is fully offline.
- **GPS logging is sacred.** Untouched; not on the bus.
- **Same SQLite DB.** Motion data joins `gps_points` locally (speed + position) via
  `api.db.canonical_timestamp`. Time alignment is NTP-over-WiFi (~ms–tens of ms); at
  60 mph, 30 ms ≈ 0.8 m — adequate for road features.
- **Deploy model.** New service(s) slot into the bare-repo + post-receive hook model.
- **Mounting.** The node is rigidly coupled to the body with a known axis alignment
  (z = vertical), magnetically as clean as practical (away from current-carrying
  wire, speakers, large steel). This is a *separate* mounting concern from the cabin
  air-quality node — almost certainly its own physical node.

---

## Architecture

```
  [ICM-20948 on ESP32 node]                    ┌─→ ingest ──→ SQLite (imu_readings, imu_events)
   SPI, raw FIFO @ 200–500 Hz                   │
        │                                       │
        ├─ slow:  1 Hz heading/tilt/g  ─────────┤
        │         sensors/<node>/imu            │
        ├─ fast:  edge features (RMS/VDV/…)  ────┼─→ processor ─→ road_segments (speed-normalized roughness)
        │         1 Hz feature vector           │   (joins IMU features × GPS speed/position)
        └─ event: threshold raw snippet  ───────┘
                  → imu_events                       └─→ frontend: Trends charts + roughness map layer on /map
```

Firmware: one **ESPHome** node (esp-idf framework). Stock components carry the add-on
sensors; the ICM-20948 is our own external component (W2). ESPHome's sensor model is
poll-based at human rates, so the high-rate vibration path has to live *inside* that
component (FIFO drain + windowed DSP, publishing only the 1 Hz result) — unproven on a
single-core C3 next to WiFi. Fallback if it doesn't hold: the driver is plain C++ and
ports to bare ESP-IDF.

---

## Road-quality method (target, not yet built)

The named metric is **IRI** (International Roughness Index), but true IRI needs a
quarter-car road *profile* — hard from raw acceleration. The pragmatic, well-precedented
target (smartphone road-roughness literature) is a **speed-normalized vertical-acceleration
roughness score**: ISO-2631-weighted RMS / VDV (vibration dose value) over short windows,
binned to GPS segments. Not calibrated IRI, but a consistent, comparable index. Speed
normalization is essential — the same bump reads differently at 20 vs 60 mph — and we
already log speed, so the normalization join is local. The gyro separates body *rotation*
(pitch over bumps, roll in corners) from *translation*, cleaning the estimate.

---

## Phases

Sequenced so the easy win lands first and the MQTT path is proven on a slow sensor
before the hard real-time DSP — same incremental, tiered instinct as the denoise work.
**Phase 1 alone satisfies the original compass goal**, so value is banked even if the
vibration DSP gets fiddly.

- **Phase 0 — Bench bring-up.** ESP32 + ICM-20948 over SPI; confirm WHO_AM_I; stream
  raw accel/gyro/mag over serial; validate axes (z = vertical) and ranges. No MQTT.
- **Phase 1 — Slow channel → platform (delivers the compass).** 1 Hz heading/tilt/g to
  `sensors/<node>/imu`; add an `imu` spec entry (`api/sensor_schema.py` — table +
  metrics ride the generic ingest); show in Systems/Trends;
  feed the skyplot parked-state glyph. Heading = tilt-compensated magnetometer + GPS-
  `track` auto-cal to start; gyro fusion later.
- **Phase 2 — High-rate vibration features.** Dedicated FIFO task at 200–500 Hz;
  windowed RMS / peak / ISO-2631 VDV (FFT band energies if on S3); published as a 1 Hz
  feature vector.
- **Phase 3 — Event snippets.** Threshold-triggered raw waveform capture stored as
  events — mirrors `track_events`.
- **Phase 4 — Processor stage.** Join IMU features × GPS speed/position → speed-
  normalized roughness per segment; rebuildable tier, same ethos as denoise.
- **Phase 5 — Map layer.** Color the track by roughness on `/`. The payoff.

---

## Codebase touchpoints (anticipated)

- **`api/db.py`** — `imu_readings` (1 Hz: heading/tilt/g + vibration features) and an
  `imu_events` snippet table mirroring `track_events`; later a derived `road_segments`
  roughness table. Heading is **circular** — store degrees, don't average naively.
- **`mqttbus/ingest.py`** — per-type insert branch(es) for the new topic(s); wildcard
  auto-registers them.
- **`processor/`** — a new stage joining IMU features × GPS speed/position → roughness
  per segment (rebuildable from raw, same ethos as denoise).
- **Frontend** — `/trends` for heading/vibration trends (heading wants a polar/compass
  widget, not a line chart); a roughness **map layer** on `/map` (Data layers panel).
- **`/skyplot`** — swap the parked-state observer-dot fallback to the compass heading;
  the moving case keeps using `track`.
- **Firmware** — `firmware/components/icm20948/` + a node YAML alongside
  `cabin-bme680.yaml` (name pending W4).
</content>
</invoke>
