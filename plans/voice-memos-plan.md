# Voice Memos Plan

> Living plan. **Started 2026-11-08.** Capture spoken notes while driving —
> "interesting restaurant over there", "this bridge is really old", "good spot to
> sleep tonight" — pinned to the van's position at the moment they were said, and
> review them later as pins on the Map with playback + an offline transcript.
> **Shaped 2026-11-08** (VM1 laptop-first, VM3 BLOB, VM4 whisper.cpp confirmed);
> no code yet — Phase 0 starts after an unrelated in-flight change lands.

## Context

The driver's UI is already the phone on the dash running the **Drive** view
(`web/src/views/Drive.svelte`: follow camera, wake lock, HUD cells, `live` store
polling the latest raw fix). A memo is a one-tap capture from there; review is a
Map-side activity (pins along the track, a drawer list) — the same split the
annotations feature already draws (capture = 📍 Bookmark Here, review = the drawer).

What exists and is load-bearing:

- **GPS snap from the raw tier** — `radio/recorder.py::gps_snap` reads the latest
  `gps_points` row, stale-gated, and stamps `lat/lon` onto a capture row. A memo
  snaps the same way, server-side, at the instant the recording starts. The van's
  GPS is the truth — never the phone's location or clock.
- **Audio tooling on the Pi** — `ffmpeg` is already a system install (radio
  stream + soundboard transcode), so normalising whatever the browser uploads is
  free. `espeak-ng`/piper are TTS, not STT — there is no speech-to-text anywhere yet.
- **User-authored, non-rebuildable data** — `annotations` is the precedent: raw
  tier, no FKs, covered by the 6-hourly `gps-db-backup` snapshot. Memos are the
  same class — they must land inside the backup path, not beside it.
- **Upload path** — nginx `client_max_body_size 64m`, the docs PUT / drone ingest
  routes already take request bodies and write files atomically.

Hard constraints found while shaping:

- **`getUserMedia` needs a secure context.** Recording works on
  `https://van.pmormr.com/` and **cannot work on the plain-HTTP fallback**
  `http://192.168.42.178/`. The fallback exists for off-grid DNS loss and cert
  expiry on a long off-grid stretch — exactly the trips where memos are most
  wanted. Local dnsmasq keeps the name resolving off-grid; the cert (90-day LE,
  renewal needs internet) is the real exposure past ~3 months out.
- **iPhone Safari** records `audio/mp4` (AAC) via `MediaRecorder` — not
  WebM/Opus — and suspends capture when the tab backgrounds or the screen locks
  (Drive's wake lock already covers the latter). Mic permission is per-origin and
  Safari may re-prompt per session unless the site is set to Allow.
- **Transcription must be offline.** The Web Speech API ships audio to Apple/
  Google — unusable off-grid. The CM5 (BCM2712, Pi 5 class) can run
  `whisper.cpp` on short clips: `base.en` at roughly 1–2× real time, so a 20 s
  memo transcribes in under a minute, asynchronously. Nothing about the
  feature needs the transcript to be instant.

## Decisions

- **VM1 — Browser capture first, from the laptop; the data model is
  source-agnostic.** v1 records in the browser from the Drive view — the
  **laptop** on the van LAN is the first capture device, the phone follows once
  the flow is proven (no new hardware either way). The schema carries a `source`
  column so a later **Pi-side capture** (USB mic + a physical dash button,
  immune to the secure-context trap and to Safari) is an additive phase, not a
  redesign. Laptop consequences: desktop Chrome records `audio/webm;codecs=opus`
  (Safari `audio/mp4`), and `localhost` is a secure context — so the whole
  capture path develops and tests locally against `uv run python -m api.app`
  before it ever touches the Pi. Laptop-only escape hatch for the plain-HTTP
  fallback: Chrome's `#unsafely-treat-insecure-origin-as-secure` flag for
  `http://192.168.42.178` — a per-machine setting, not a fix, but it means the
  laptop can record off-grid with an expired cert where the phone can't.
- **VM2 — Two-phase create: `POST /api/memos` snaps position + time, then
  `PUT /api/memos/<id>/audio` uploads the blob.** The row exists the moment the
  button is pressed (server timestamp, `gps_snap` lat/lon), so a failed or slow
  upload never loses *where/when*, the client can retry the PUT, and a text-only
  memo is the same object without audio. Mirrors `radio_transmissions`
  (`audio_path` nullable, row outlives audio).
- **VM3 — Audio stored as a BLOB in the main DB, not as files.**
  Memos are low-volume (a 30 s AAC/Opus clip ≈ 100–250 KB; a thousand memos ≈
  a few hundred MB) and must be backed up — in the DB they ride the existing
  6-hourly snapshot + rsync for free. Files would need a second backup job
  (`backup_db.py` covers only the DB, deliberately). The radio tier chose files
  because it is a high-volume, *pruned* stream; memos are the opposite. Revisit
  if volume ever argues otherwise — the `audio_path` fallback is one column.
- **VM4 — Transcription = `whisper.cpp` (`whisper-cli`) via subprocess, driven by a
  timer oneshot.** A system install while online (binary + `base.en`
  model under `/mnt/nvme/`), the same offline-constraint reading as `ffmpeg`/
  `espeak-ng` — no new Python dep. `gps-memo-transcribe.timer` (1-minutely) drains
  `transcript_state='pending'` rows: ffmpeg → 16 kHz mono WAV → whisper → store
  `transcript` + `transcript_model`. `Nice=10`, one clip at a time; the logger
  and processor never notice. Timer oneshots are never restarted by the deploy
  hook — the right shape for a bursty job.
- **VM5 — Store the browser's original bytes + MIME; transcode only transiently.**
  Desktop Chrome's `audio/webm;codecs=opus` plays in Chrome; the iPhone's
  `audio/mp4` plays everywhere Apple. Re-encoding to one canonical format buys
  cross-browser playback at the cost of a lossy second pass and a Safari-Opus
  compatibility question. With laptop + phone both capturing (VM1), the
  cross-device playback case is real but not v1: store the original, and
  revisit a canonical format (Opus in CAF/WebM, or AAC) when the phone joins —
  by then Phase 0's whisper transcode path exists to lean on.
- **VM6 — Capture is tap-to-start / tap-to-stop with a hard cap (60 s), no VAD
  in v1.** Hold-to-talk fails on bumpy roads; silence detection is a tuning
  project (road noise) — park it as an open item. A visible recording state +
  elapsed counter + the cap are the whole UX.
- **VM7 — Memos are a separate table, not annotations.** Annotations are
  *axis-level named windows* (pure time metadata any tier replays against). A
  memo is a point *content* object (audio, transcript, position). Keep them
  distinct; "promote this memo to an annotation / a place" is a later action,
  not a shared table.
- **VM8 — Review lives on the Map (pins + drawer), capture on Drive; no new tab.**
  Twelve destinations is already the cap the mobile "More" overflow absorbs. The
  Map's existing annotations drawer pattern gains a **Memos** list (play,
  transcript, edit, delete, jump-to); memo pins render on the track; Home gets a
  "N memos today" glance.

## Phase 0 — Spike the two unknowns (half a day, no commits needed)

- [ ] **Browser capture proof (laptop, local dev)**: a throwaway page against
      `uv run python -m api.app` on `localhost` — `MediaRecorder`, 20 s clip,
      upload to a scratch route. Confirm the permission flow, the MIME Chrome
      and Safari actually emit, and that the clip plays back from a BLOB
      response. The iPhone Safari pass (wake lock held, per-session permission
      re-prompt) is a follow-up on the https origin when the phone joins.
- [ ] **whisper.cpp on the CM5**: build/install, time `tiny.en`/`base.en`/
      `small.en` on a 20 s cabin clip recorded at highway speed (road noise is
      the real test). Pick the model from accuracy vs seconds-per-clip.

## Phase 1 — Data model + API + capture (the feature)

- [ ] `api/db.py`: `voice_memos` (`id`, `timestamp` ms-UTC canonical, `lat`,
      `lon`, `heading`, `speed` — the snap carries `track`/`speed` too, cheap
      and disambiguates "over there" later — `source`, `duration_s`, `mime`,
      `audio` BLOB, `transcript`, `transcript_state` pending|done|failed|none,
      `transcript_model`, `title`, `notes`, `created_at`). Index on `timestamp`.
- [ ] `common/` (or `api/`) helper: lift `gps_snap` out of `radio/recorder.py`
      into a shared stale-gated latest-fix snap so radio + memos use one.
- [ ] `api/routes/memos.py`: `POST /api/memos` (snap + create) ·
      `PUT /<id>/audio` (size-capped, MIME-allowlisted) · `GET /api/memos`
      (time window, same params idiom as `/api/points`) · `GET /<id>/audio`
      (Range-capable, from BLOB) · `PATCH /<id>` (title/notes/transcript edit) ·
      `DELETE /<id>`.
- [ ] Drive: a **🎙 memo button** in the HUD cluster (beside ⌖ Recenter) —
      recording state, elapsed, 60 s cap, toast on save/failure; the blob is
      kept in memory and the PUT retried on failure. `lib/memos.ts` owns the
      recorder + API; capture gated to secure contexts with a clear "needs
      https" state on the plain-HTTP fallback.
- [ ] Tests: route tests via the Flask client (`tests/conftest.py` temp DB):
      create snaps the latest fix, stale fix → null lat/lon, upload caps/MIME,
      Range playback, delete. Pure tests for the state machine + MIME checks.
- [ ] Build + commit `static/dist/`; `git push all main`.

## Phase 2 — Offline transcription

- [ ] `memos/transcribe.py` (new package, enumerate in `pyproject` packages):
      drain pending rows → ffmpeg to WAV → `whisper-cli` → write transcript;
      per-row failure isolation (`failed` + reason, never a stuck queue); a
      vocabulary `--prompt` (town names from the ring? later).
- [ ] `deploy/gps-memo-transcribe.{service,timer}` (1-minutely, `Nice=10`,
      enabled-gated like the sensor readers). Trap: add the per-unit block to
      the post-receive hook on the Pi for the brand-new unit.
- [ ] System install (document in CLAUDE.md's offline system-package list):
      whisper.cpp binary + model path under `/mnt/nvme/`, env-overridable
      (`GPS_WHISPER_BIN`/`GPS_WHISPER_MODEL`).
- [ ] Drive shows the transcript appear on the last memo (poll the row once
      after save — no live push needed).

## Phase 3 — Review surface

- [ ] Map: memo pins on the track (window-aware, like drone/phone layers);
      click → InspectPanel card with play + transcript.
- [ ] Map drawer: a **Memos** list (newest-first keyset paging like the radio
      log) — play, inline transcript/title edit, delete, jump-to-time.
- [ ] Home glance: today's memo count + the latest transcript line.
- [ ] Trends/TimeDock: memo ticks on the time strip (the annotation-band draw
      pass already exists).

## Phase 4 — Hands-free + Pi-side capture (deferred until Phase 1 has road time)

- [ ] **Pi-side source**: USB mic in the cabin + a physical dash button (GPIO or
      a USB foot-switch) → the same `voice_memos` row via the same API, `source
      = 'pi'`. Removes the HTTPS dependency and all Safari behaviour from the
      critical path. Hardware: a mic that tolerates road noise (cardioid, close
      to the driver).
- [ ] Browser VAD auto-stop (AnalyserNode RMS, tuned against highway noise).
- [ ] "Promote" actions: memo → range annotation; memo → place (depends on how
      user-authored rows survive the places re-import — check `places.md` first).

## Open items / notes

- **HTTPS-only capture** (VM1) — accepted for v1: the laptop has the Chrome
  flag escape hatch; the phone doesn't. If the phone becomes the primary capture
  device and a long off-grid stretch bites, pull Phase 4's Pi-side source forward.
- **Whisper model + CPU** — Phase 0 decides `base.en` vs `small.en`; measure
  wall time and thermal on the CM5 while the normal services run.
- **Memo while parked at 1 Hz / no fix** — snap returns null lat/lon when
  stale; the row still records time, and the UI should say "no position".
- **Mic button on desktop vs phone** — one button, same place (beside
  ⌖ Recenter); the laptop is the first user of it, so size it for a trackpad
  tap *and* a thumb.
- **Multiple phones** — any device on the LAN can record (no auth, trusted LAN);
  `source` could carry a device label later.

## Related

`.claude/modules/radio.md` (R8 recorder design — `gps_snap`, row-outlives-audio
precedent) · `.claude/modules/frontend.md` (Drive view, annotations drawer
pattern, Map chrome) · `.claude/modules/deploy.md` (enabled-gated units, timer
oneshots, hook restart matrix) · `tools/backup_db.py` (what the backup covers —
the reason for VM3).
