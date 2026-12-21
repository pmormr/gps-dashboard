# Meshtastic Platform Plan (LILYGO T-Beam S3 Core)

> Living plan. Check items off as they land, record decisions inline. Markup
> welcome — leave comments against any row and we'll resolve them before writing
> code.
>
> **Iteration 1** (2026-06-29) — scoped the subsystem and **closed Phase 0
> feasibility on the live node** (probed at `192.168.42.179`). Locked the
> integration vector (**M1 — native TCP-API daemon**, not MeshMonitor), the scope
> (positions on Map + Systems health + two-way messaging — telemetry-into-sensors
> deferred), and the daemon-owns-the-connection model (M2). Open before Phase 1
> coding: the send-IPC mechanism (M-IPC), a stable node address, and the new nav
> tab name/icon.
>
> **Iteration 2** (2026-06-29) — clarified the **north-star: a hiking command
> center**. A person carries a paired node out of cell/WiFi but in LoRa range of
> the van; they message the van **two-way**, and the van **proactively polls** them
> for position + connectivity. This elevates messaging to core (**M8** — DM +
> delivery ACK as the safety link) and adds **active polling** of tracked nodes
> (**M7**). Phases reshaped: 2 = the active link (DM/ACK + poll), 3 = the hiking
> command-center UI; telemetry/track-lines/correlation slide to Phase 4.
>
> **Iteration 3** (2026-12-20) — M3 approved and the dep added; Phase 1 split into
> **1A ingest** (schema + daemon + unit + mapping tests — **deployed, soaking**)
> and **1B read path** (routes + Map overlay + Systems card). Outbox-row
> send IPC and the `mesh/` package name confirmed. Stock firmware on every node;
> MeshCore is parked (see Eliminated pathways).

## Context

A Meshtastic node — a **LILYGO T-Beam S3 Core** (onboard u-blox GPS + SX1262 LoRa
+ ESP32-S3) — was added to the van and joined the van WiFi (`vannet`) at
`192.168.42.179`. It's a peer telemetry/comms stream alongside GPS, sensors, OBD,
Victron, drone, and radio, and reuses the project's shape: a standalone Pi-side
service + Flask routes + a page, with data on the **same** SQLite time axis so mesh
positions correlate with the van's own GPS track.

**North-star use case — a hiking command center.** Someone carries a paired
Meshtastic node on a hike, beyond cell/WiFi but within LoRa range of the van. They
**message the van two-way** (the safety/comms link), and the van **proactively
polls** their node for **position and connectivity** on a schedule — so the van
always holds a recent fix and a reachable / last-contact signal even when the
hiker's node isn't broadcasting. This makes **messaging + active polling core**
(not deferred extras) and points the map overlay at *live hiker tracking*.

**Meshtastic exposes three interfaces on the node:**

- **TCP API — `:4403` (protobuf).** Full fidelity: streams every received packet
  (positions, nodeinfo, telemetry, text), serves the persisted node DB on connect,
  and can **send** text. This is the vector we build on (M1). The connection is
  stateful and single-owner in practice — only a few concurrent clients, each
  pays a full config handshake on connect.
- **HTTP — `/json/report` (JSON).** The van node's *own* device telemetry only
  (battery, airtime, channel utilization, WiFi RSSI). No node DB, no positions, no
  messages. A zero-decode liveness/fallback signal.
- **MQTT.** Disabled, and pointed at the *public* server. We are **not** using it
  (M1). If it were ever enabled it must target the van's local mosquitto with
  `mapReportingEnabled` off — otherwise the van's position publishes to the global
  map. (Out of scope; noted so it isn't enabled by accident.)

What the integration delivers (the chosen scope):

- **Mesh node positions on the existing MapLibre map** — other nodes as a Layers-
  panel overlay next to the van track / drone tracks / annotations. The standout
  off-grid situational-awareness feature. Renders offline (our basemaps already do).
- **Van-node health in Systems** — battery / channel utilization / air-util / RSSI
  / nodes-heard / service state, as a Systems card.
- **Two-way text messaging** — send/receive mesh text from a new **Mesh** tab.

## Decisions

- **M1 — Native build on the TCP-API daemon (not MeshMonitor).** Build mesh data
  into the dashboard rather than deploy a standalone console. Rationale: the value
  is mesh nodes on *our* offline map + Systems + one correlated SQLite/time axis,
  in one Python/uv/systemd stack. MeshMonitor (Yeraze/meshmonitor, BSD-3,
  React+Node+**Docker**, arm64 image exists) is a polished mesh console but a
  separate app/port/DB/stack with online map tiles — it can't put nodes on the van
  map or correlate with the GPS track, and it'd stand up Docker on a deliberately-
  Python Pi. Kept as a **reference implementation / fallback**, not a dependency.
- **M2 — Daemon owns the single TCP-API connection.** A long-lived standalone
  service holds the `:4403` connection (peer to the logger/processor — a standalone
  SQLite writer, *not* on the MQTT bus), receives packets → writes the mesh tables,
  and is the **sole** API client (the connection limit + per-connect handshake make
  a transient per-request Flask connection wrong). Mirrors the
  "daemon-owns-the-device, app is a thin client" model proven by `radio-control`
  (rigctld). Uses the official **`meshtastic` Python lib** over TCP (M3).
- **M3 — `meshtastic` Python lib as the protobuf layer.** Adds `meshtastic`
  (transitively `protobuf`, `pyserial`, `pypubsub`, and `bleak` — BLE, unused but
  not separable). Runtime is pure-Python protobuf over a TCP socket → **offline-
  clean** (internet only at `uv sync`, cached). Chosen over hand-rolling a protobuf
  client. **Approved 2026-12-20.** `bleak` drags in `dbus-fast` on Linux; the whole
  tree resolves wheels-only for the Pi (aarch64, cp311).
- **M4 — Data model (mirrors the drone tier).** Mesh is its own entity tier,
  fully rebuildable from the live node DB on reconnect; never touches `gps_points`/
  `track_points`. Schema added in `api/db.py` (the project's migration home),
  canonical ms-UTC timestamps throughout:
  - `mesh_nodes` — registry, one row per node with its latest state embedded (like
    `sensors` rows / `drone_flights`): identity, link (`hops_away`/`snr`), device
    metrics, `last_lat`/`last_lon`/`last_alt`/`last_position_utc`,
    `first_heard_utc`/`last_heard_utc`, `is_self`. Fed by the node-DB seed on every
    connect and by live NODEINFO/telemetry/position packets; a partial update never
    erases a field, and heard time + position only move forward (a seed can be older
    than a live packet). **Phase 2 adds** `tracked`, `poll_interval_s`,
    `last_contact_utc` (M7) by `ALTER TABLE`.
  - `mesh_positions(id, node_num, timestamp, lat, lon, altitude, precision_bits,
    source, snr)` — position time series from **live packets only** (mirror
    `drone_track_points`). `timestamp` = the sender's fix time when plausible, else
    the Pi's receive time; unique on `(node_num, timestamp)`. A repeat of the node's
    previous lat/lon is **not stored** (fixed and precision-truncated nodes
    rebroadcast one point forever — "still alive" is `last_heard_utc`'s job).
    `source` in `broadcast`|`requested` (M7 polls land here too). `precision_bits`
    separates a full fix (32) from a public-channel km-grid one (13).
  - `mesh_checks(id, node_num, timestamp, kind, ok, rtt_ms, hops, snr)` — active-poll
    results (M7), **created in Phase 2**. `kind` in `position`|`traceroute`; one row
    per poll attempt (`ok=0` on timeout). Backs the connectivity/last-contact signal
    + the silent-node alarm (M9).
  - `mesh_messages(id, timestamp, packet_id, from_num, to_num, channel, text, snr,
    rssi, hops_away, direction, status)` — text both ways. `direction` in `rx`|`tx`;
    `status` NULL for rx, `queued`|`sent`|`acked`|`failed` for tx (the DM delivery
    ACK — M8). `(from_num, packet_id)` is the rx dedup key. Backs the chat thread
    **and** is the send queue: Flask inserts a `tx`/`queued` row, the daemon drains
    and updates status (the outbox lives in this table — confirmed 2026-12-20).
- **M5 — Enabled-gated, address-configured service.** `deploy/mesh-listener.service`,
  enabled-gated like `radio-control`/`sensor-obd`/`sensor-victron` (won't crash-loop
  if the node is unreachable). Node host via env (`GPS_MESH_HOST`, default
  `192.168.42.179`); the unit installs via the existing `deploy/*.service` glob, plus
  an enabled-gated restart stanza in the post-receive hook (mirror radio 1i). The
  node's DHCP lease should be **reserved** so the address is stable (M-ADDR). The
  hook lives on the Pi, not in the repo — the restart stanza is a manual on-Pi edit.
- **M6 — Privacy / channel.** Receiving positions/telemetry/text and sending text over
  the TCP API need **no** node reconfig (unlike the MQTT path), and we don't enable
  MQTT or map reporting. The node is on the public default-key LongFast channel at
  reduced position precision (`positionPrecision: 13`, ~km). For the hiking use case
  that's both coarse and public — so a **private, full-precision channel** shared by
  the van + hiker nodes is likely wanted (better fixes, off the public mesh, PKC DMs).
  Open (M-CHAN); not a Phase-1 blocker (passive ingest works on any channel).
- **M7 — Active polling of tracked nodes.** The daemon runs a poller: for each
  `tracked` node, on `poll_interval_s`, send a **position request** (Position packet,
  `want_response`) and record a `mesh_checks` row — the reply yields position +
  reachability + SNR/hops in one round-trip. **Adaptive + conservative:** skip the
  active poll if a fresh `broadcast` position already arrived inside the window; only
  `tracked` nodes are polled; default interval in **minutes** (LoRa airtime + the
  remote battery + mesh congestion are the cost — US 915 has no hard duty cycle but
  the budget is real). Traceroute is an optional heavier diagnostic (`kind`).
- **M8 — DM + delivery ACK as the comms link.** Van↔hiker messaging is **direct
  messages** to a node num (PKC-encrypted; the node has PKC on), **not** channel
  broadcast — DMs get a delivery ACK, so `mesh_messages.status` (`sent`→`acked`/
  `failed`) is a real "did it get through?" signal, first-class in the UI. Channel
  chat can come later; the safety link is DMs.
- **M9 — Silent-node alarm (reuse the alarm platform).** "Tracked node silent
  > N min" is the core safety signal — wire it as an `alarm_rules` row raising
  `alarm_events` (reuse the sensor-platform alarm tables) off `last_contact_utc`,
  rather than building new alerting. Design-in; lands with the hiking UI (Phase 3).
  **Dependency gap:** only the tables exist — the alarm evaluator
  (`mqttbus/alarms.py`) is unbuilt, so 3b either builds it or does a minimal check
  of its own. Decide at Phase 3.

## Library + node traps (found building 1A)

- **pypubsub holds listeners weakly.** A lambda or a bound method of a temporary
  object subscribed inline is collected at once and silently never fires. The
  daemon's `EventBridge` lives for the whole process for this reason.
- **The node pushes its own device telemetry to the API about once a minute**, even
  on a silent mesh. That is the staleness watchdog's basis: no data for 5 min means
  the link is dead, not the mesh quiet (off-grid, hours of mesh silence is normal).
- **The node replays a backlog on connect.** It queues what it hears while no API
  client is attached and delivers it all at once — over an hour's worth on the first
  deploy. Packets are therefore dated by the node's `rxTime`, never by arrival; the
  Pi's clock is only the fallback when `rxTime` is missing or implausible.
- **The library retries a dropped socket once on its own**, re-downloading the node
  DB; `meshtastic.connection.lost` fires only when that retry fails. Node-DB entries
  arrive on `meshtastic.node.updated` both times, so the seed needs no special path.
- **`close()` can race a fresh heartbeat timer** that then re-arms every 5 min for
  the life of the process; the daemon cancels it after closing.
- **Protobuf omits zero values from the dicts:** an absent `role` is `CLIENT`, an
  absent `channel` is 0, an absent `hopLimit` is 0. `hopStart` absent = hops unknown.
- **The van node's battery fields are junk** (8.18 V at 0 % — no cell fitted), and
  as of 2026-12-20 it reports **no GPS fix** (its own position entry is a bare time).
  The Systems card (1g) must not present either as real.

## Eliminated pathways

- **One radio receiving Meshtastic + MeshCore (custom firmware).** An SX1262 has one
  demodulator on one frequency/SF/bandwidth; LongFast is 906.875 MHz / SF11 / 250 kHz
  and MeshCore's US preset is 910.525 MHz / SF7 / 62.5 kHz. Time-slicing is lossy and
  means owning a merged fork. If MeshCore returns, it is a **second radio** on stock
  companion firmware with the merge done on the Pi (a `network` column on the mesh
  tables + a second adapter).

## Phase 0 — Feasibility — **DONE (2026-06-29)**

Probed the live node (`uvx meshtastic --host 192.168.42.179 --info` + `/json/report`):

- [x] **Reachable** from the dev laptop over the site link (~60–100 ms) and from the
      Pi's LAN; TCP `:4403` open, HTTP `/json/report` + `/api/v1/...` served.
- [x] **Identity:** `!435a7e7c` / num `1130004092`, "Meshtastic 7e7c", hw
      `LILYGO_TBEAM_S3_CORE`, firmware **2.7.15** (VANILLA), role **CLIENT**, PKC on.
- [x] **Radio:** US region, **LONG_FAST**, 906.875 MHz, hop limit 3, txPower 30; single
      PRIMARY channel on the **default public key** (`AQ==`).
- [x] **GPS:** `gpsMode: ENABLED` (no fix yet — rebooted), broadcast 900 s / smart-on.
- [x] **MQTT** disabled (public server); **telemetry module** all off.
- [x] **Mesh DB:** 200 nodes known, **121 with positions** (mostly stale pre-reboot) —
      confirms the node DB is rich and worth surfacing.
- [x] **Send path exists:** the TCP API `sendText` is available (firmware supports it).
- **Security note (not for the repo):** the config dump exposes the node's private key
  and the WiFi PSK — these go in **neither** the repo, the vault, nor memory.

## Phase 1A — Ingest (schema + daemon) — **deployed 2026-12-20, soaking**

Python only, invisible when deployed: an enabled-gated service writing `mesh_*`
tables. Deployed first so the reconnect logic soaks against the real node and 1B
builds against real data.

- [x] **1a — dep:** `meshtastic` added to `pyproject.toml` + `uv.lock` (M3). The first
      push carrying this lock needs the Pi **online** — its `uv sync` fetches seven new
      wheels into the cache; offline deploys are clean after that.
- [x] **1b — schema:** `mesh_nodes` / `mesh_positions` / `mesh_messages` in `api/db.py`
      (M4).
- [x] **1c — daemon:** `mesh/listener.py` (connection, watchdog, backoff) over
      `mesh/packets.py` (pure dict → row mapping) and `mesh/store.py` (writes).
      Smoke-tested against the live node on a throwaway DB: 200-node seed, live
      telemetry + positions, heartbeat line each minute.
- [x] **1h (mapping half) — tests:** `tests/test_mesh_packets.py` +
      `tests/test_mesh_store.py`, synthetic fixtures shaped like captured dicts.
- [x] **1d — service:** `deploy/mesh-listener.service` enabled on the Pi (M5); the
      post-receive hook has its enabled-gated restart stanza (restarts when `mesh/`
      or the unit changed — a change to `api/db.py` or `common/` alone does not).
- [ ] **1j — soak:** after a few days deployed, read the journal for reconnects /
      watchdog trips and sanity-check row growth before starting 1B. Known wart:
      the first connect (2026-12-21T00:00:38Z) predates the `rxTime` fix, so four
      `mesh_positions` rows and some `last_heard_utc` values carry that instant.

## Phase 1B — Read path (routes + Map overlay + Systems card)

- [ ] **1e — routes:** `api/routes/mesh.py` — `GET /api/mesh/nodes` (registry + latest
      state, `bbox=`/`start=`/`end=` filters like `/api/drone/flights`),
      `GET /api/mesh/status` (van-node health from the `is_self` row). Read-only.
- [ ] **1f — Map overlay:** a `mesh.ts` overlay controller + a Data-layers "Mesh"
      toggle (mirror the drone overlay path), node markers (short name, colored by
      last-heard freshness / SNR), tap → popup (name, hw, battery, SNR, hops, last
      heard).
- [ ] **1g — Systems card:** van-node mesh health (channel-util / air-util / RSSI /
      nodes-heard / service state) in `views/Systems.svelte` — battery + GPS only
      once they read real (see traps).
- [ ] **1h (route half) — tests:** `/api/mesh/*` route JSON against a temp DB (the
      `conftest.py` pattern).
- [ ] **1i — docs:** a `.claude/modules/mesh.md` module + CLAUDE.md pointer
      (`/api/mesh/*`, Offline-Constraint note for the `meshtastic` dep), and the device
      in the network-docs vault (`van-meshtastic.md`, **no keys**) + a memory pointer.

## Phase 2 — Active link (DM messaging + position/connectivity polling)

The comms link. DM send and the poller share one piece of plumbing — the daemon
sends a packet and tracks the response/ACK — so they land together.

- [ ] **2a — DM send IPC (M-IPC):** Flask `POST /api/mesh/messages` inserts a
      `tx`/`queued` `mesh_messages` row (dest = node num); the daemon drains queued rows
      (short poll), calls `sendText(..., wantAck=True)`, and updates `status`
      (`sent`→`acked`/`failed`) from the ACK callback. Recommended over a control socket:
      offline-robust, survives daemon restarts, trivially testable, LoRa airtime hides
      the poll interval.
- [ ] **2b — poller (M7):** per `tracked` node, on `poll_interval_s`, send a position
      request (`want_response`); record a `mesh_checks` row + land any returned fix in
      `mesh_positions` (`source='requested'`) and bump `last_contact_utc`. Adaptive
      (skip if a fresh `broadcast` arrived) + conservative defaults.
- [ ] **2c — read API:** `GET /api/mesh/messages?since=&with=` (DM thread + new),
      `POST /api/mesh/nodes/:num/track` (flag tracked + interval),
      `GET /api/mesh/nodes/:num` (latest position + connectivity from `mesh_checks`).
- [ ] **2d — tests + docs:** outbox drain + ACK status transitions; poller adaptivity +
      timeout→`ok=0`; route tests; CLAUDE.md.

## Phase 3 — Hiking command-center UI

The payoff view — live situational awareness for someone on the trail.

- [ ] **3a — tracked-hikers panel:** new nav item + route + `views/Mesh.svelte` — per
      tracked node: live position on the map, **last-contact age**, **signal bars**
      (SNR/hops from `mesh_checks`), battery, and the **DM thread** (list + composer,
      delivery-ACK ticks). Mesh is one more nav destination on top of the shell's
      twelve (name/icon — M-TAB).
- [ ] **3b — silent-node alarm (M9):** an `alarm_rules` row ("tracked node silent
      > N min") raising `alarm_events` off `last_contact_utc`; surface on the panel +
      Home glance.
- [ ] **3c — map breadcrumb:** per-tracked-node track polyline from `mesh_positions`
      (the hiker's trail), distinct from the passive all-nodes overlay (1f).

## Phase 4 — Deferred / optional

- [ ] **Environmental telemetry → sensor platform.** Fold node env/power telemetry into
      `sensors`/readings + `/trends` charts (not in the chosen scope; revisit if a node
      carries sensors).
- [ ] **Channel chat** (broadcast threads) alongside the DM safety link (M8).
- [ ] **Correlation views** — mesh-node position vs. the van's GPS track over a time
      window (range/bearing to a node along the trip).

## Open questions (resolve in walk-through)

- **M-CHAN — private full-precision channel?** A shared van+hiker channel (PKC DMs,
  full position precision, off the public mesh) vs. staying on public LongFast. Affects
  fix quality + privacy, not the Phase-1 read path. Confirm direction (and whether to
  set it up on the nodes).
- **M-POLL — default poll cadence + adaptivity (M7).** Proposed: minutes-scale default
  (e.g. 3–5 min), per-node configurable, skip-if-fresh-broadcast. Confirm the number and
  whether to also support traceroute polls.
- **M-ALARM — silent-node threshold (M9).** "Tracked node silent > N min" — pick N
  (e.g. 15–30 min) at Phase 3.
- **M-ADDR — stable node address.** Reserve `192.168.42.179` as a DHCP lease on the van
  router (preferred) vs. rely on the env override / mDNS. Confirm.
- **M-TAB — nav tab name + icon** for the hiking/messaging surface (e.g. "Mesh" 📡 /
  🕸️ / 💬). Minor; decide at 3a.

## Sibling subsystem: phone-over-IP position tracking

> Landed 2026-08-28 — OwnTracks → Recorder on rex-nas → van pull, now the live
> tier in `.claude/modules/phone.md`. Still deliberately not part of this plan
> (different transport/tool/connectivity); the two converge only at the shared
> "tracked entities" map overlay (deferred there until this plan gives it a
> second live source). The caveat stands both ways: van + phone both off-grid
> is LoRa-only — an argument for both transports.
