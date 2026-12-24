# Voice Memos Plan

> Living plan. **Started 2026-11-08.** Capture spoken notes while driving —
> "interesting restaurant over there", "this bridge is really old", "good spot to
> sleep tonight" — pinned to the van's position at the moment they were said, and
> review them later as pins on the Map with playback + an offline transcript.
> **Shaped 2026-11-08** (VM1 laptop-first, VM3 BLOB, VM4 whisper.cpp confirmed).
> **Phase 0 spiked 2026-12-23** — both unknowns answered on proxies, two
> real-world passes left (below). **Phases 1–2 built + deployed the same day** —
> the 🎙 button is live on Drive and memos are transcribed on the Pi within
> about a minute. Next: Phase 3, the review surface on the Map.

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
- **Chrome is the only browser** — on the laptop (macOS) and the phone
  (Android). Both record `audio/webm;codecs=opus` via `MediaRecorder`, so there
  is one capture format and one playback path. Mic permission is per-origin and
  sticks once allowed. Unverified on the phone: whether a capture survives the
  tab backgrounding or the screen locking (Drive's wake lock covers the lock).
- **Transcription must be offline.** The Web Speech API ships audio to Apple/
  Google — unusable off-grid. The CM5 (BCM2712, Pi 5 class) runs `whisper.cpp`
  on short clips well inside real time: `base.en` transcribes a 17 s memo in
  ~8 s on four threads, ~13 s on two (Phase 0). Nothing about the feature
  needs the transcript to be instant.

## Decisions

- **VM1 — Browser capture first, from the laptop; the data model is
  source-agnostic.** v1 records in the browser from the Drive view — the
  **laptop** on the van LAN is the first capture device, the phone follows once
  the flow is proven (no new hardware either way). The schema carries a `source`
  column so a later **Pi-side capture** (USB mic + a physical dash button,
  immune to the secure-context trap) is an additive phase, not a redesign.
  Laptop consequences: `localhost` is a secure context — so the whole capture
  path develops and tests locally against `uv run python -m api.app` before it
  ever touches the Pi. Escape hatch for the plain-HTTP fallback: Chrome's
  `#unsafely-treat-insecure-origin-as-secure` flag for `http://192.168.42.178`
  — a per-device setting, not a fix, but it means a device can record off-grid
  with an expired cert. Proven nowhere yet; Android Chrome lists the flag, so
  the phone pass checks it.
- **VM2 — Two-phase create: `POST /api/memos` snaps position + time, then
  `PUT /api/memos/<id>/audio` uploads the blob.** The row exists the moment the
  button is pressed (server timestamp, `gps_snap` lat/lon), so a failed or slow
  upload never loses *where/when*, the client can retry the PUT, and a text-only
  memo is the same object without audio. Mirrors `radio_transmissions`
  (`audio_path` nullable, row outlives audio).
- **VM3 — Audio stored as a BLOB in the main DB, not as files.**
  Memos are low-volume (Opus at 32 kbit/s measures ~3.7 KB/s: a 30 s clip ≈
  110 KB, the 60 s cap ≈ 220 KB; a thousand memos ≈ 100–200 MB) and must be
  backed up — in the DB they ride the existing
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
  Both capture devices are Chrome, so every memo is `audio/webm;codecs=opus`
  and plays on both — no canonical-format pass. The recorder asks for a speech
  bitrate (`audioBitsPerSecond`), since Chrome's default is 128 kbit/s. The
  only transcode is the worker's transient WAV (VM4, VM9). The `mime` column
  stays, so a later Pi-side source is free to store something else.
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
  Twelve destinations is already the cap the mobile "More" overflow absorbs.
  Memos are a **data layer** (a `layerRegistry.ts` entry, a Data layers row) —
  pins follow the time window like the phone track; the annotations drawer
  pattern gains a **Memos** list (play, transcript, edit, delete, jump-to); Home
  gets a "N memos today" glance.
- **VM9 — A memo carries a waveform envelope, derived by the worker, not at
  record time.** The radio log's `WaveformPlayer.svelte` needs a stored
  0..255 envelope, and `radio/transmit.py::wav_envelope` already derives one
  (plus an exact duration) from a mono S16 WAV — exactly what the transcription
  worker makes transiently for whisper. So the worker's first step, before and
  independent of whisper, is WAV → `waveform` + `duration_s`; the column is in
  the Phase 1 DDL (nullable) so nothing is hand-`ALTER`ed later. Unlike radio
  the audio is never pruned, so the envelope is rebuildable — a missing one
  falls back to a plain `<audio>` element.

## Phase 0 — Spike the two unknowns (done 2026-12-23, on proxies)

- [x] **Browser capture proof (laptop, local dev)** — a throwaway page + scratch
      Flask server on `localhost`, driven in headless Chrome 159 with a fake
      microphone fed a spoken test clip. Findings:
  - `MediaRecorder` emits **`audio/webm;codecs=opus`**, mono 48 kHz.
    `recorder.mimeType` is empty until `start()` — read it after.
  - **Default bitrate is 128 kbit/s** (274 KB for 17 s). `audioBitsPerSecond:
    32000` is honoured (62 KB for 17 s); 24000 also works (48 KB).
  - The two-phase create works as designed: row first, then `PUT` the blob.
  - A BLOB plays back through `send_file(BytesIO, conditional=True)` —
    **Range answers 206** with no extra code.
  - The `<audio>` element reports a **finite duration** (16.92 s) and seeks; the
    old Chrome "WebM duration = Infinity" quirk did not appear, so
    `WaveformPlayer`'s click-to-seek needs no workaround.
  - `decodeAudioData` decodes the stored bytes — a client-side envelope is
    possible, but VM9 keeps it in the worker.
- [x] **whisper.cpp on the CM5** — v1.9.6 built in ~3 min at
      `/mnt/nvme/whisper/whisper.cpp` (the Pi has gcc but no cmake; built with
      `uvx cmake`, nothing installed system-wide). Wall time for the 17 s clip,
      `nice -n 10`, normal services running (ffmpeg → WAV adds ~0.25 s):

  | model | file | 4 threads | 2 threads | 51 s clip (4 t) | SoC temp after its pass |
  |---|---|---|---|---|---|
  | `tiny.en` | 78 MB | 3.5 s | 5.7 s | 8.1 s | 56 °C |
  | `base.en` | 148 MB | 8.0 s | 13.0 s | 19.2 s | 62 °C |
  | `small.en` | 488 MB | 24.0 s | 39.8 s | 57.4 s | 75 °C |

  The passes ran back to back from 47 °C, so the temperatures accumulate.
  Accuracy on the proxy (TTS speech through Chrome's Opus encoder, mixed with
  low-passed brown noise at +10/+5/0/−5 dB SNR): `tiny.en` mishears "awning"
  even clean, adds errors at every step down and garbles a whole sentence at
  −5 dB; `base.en` is exact when clean, slips one homophone ("passed" for
  "past") at +10/+5 dB and one more word at 0 dB; `small.en` fixes the
  homophone and little else, and both lose the same phrase at −5 dB.
  **Pick: `base.en` on two threads** — ~13 s a memo, two cores left for
  everything else, a third of `small.en`'s run time. The logger's heartbeat
  never moved during the runs.
- Traps found: **ffmpeg must run with `-nostdin`** (it ate the driving shell
  script's stdin over ssh; a subprocess wants `stdin=DEVNULL`); the default
  build links `whisper-cli` against `.so` files in its build tree, so it runs
  in place but does not relocate — build `-DBUILD_SHARED_LIBS=OFF` for the
  Phase 2 install.
- **First real recordings (2026-12-23, laptop mic, parked, a stream talking in
  the background)** — four memos of 2–6 s. `base.en` transcribed all four
  exactly; `tiny.en` and `small.en` each missed "mid-capture". The background
  voices did not reach any transcript. Cost is flat for short clips (whisper
  pads to a 30 s window): ~5 s on four threads for `base.en`, ~18 s for
  `small.en`. `base.en` stands.
- **Trap — a suspended capture lies about its length.** Closing the laptop lid
  mid-memo kept the 5.5 s said before it and uploaded them on wake, but the
  client's elapsed time read 24.8 s (wall clock across the sleep). So the
  stored `duration_s` is only a hint until the worker writes the decoded
  length (VM9) — nothing may seek or draw against it before then.
- [ ] **Real cabin clip** — still wanted at highway speed: road noise through
      the mic is the case the recordings above do not cover. Same clip settles
      whether Chrome's `noiseSuppression` (on by default) helps or hurts whisper.
- [ ] **Phone pass (Android Chrome, https origin)** — capture works
      (2026-12-23: three memos, WebM/Opus, stored and decoded lengths agree,
      all transcribed correctly) and the plain-http gate is confirmed on
      device. Still unobserved on the phone: a capture across tab-background
      and screen-lock, and the insecure-origin flag.

## Phase 1 — Data model + API + capture (deployed 2026-12-23)

- [x] **`voice_memos`** in `api/db.py` (the DDL comment is the column
      reference). `transcript_state` starts `none` and becomes `pending` when
      audio lands, so memos recorded before Phase 2 exists are already queued
      for it.
- [x] **`common/fix.py::snap_latest_fix`** → `FixSnap(lat, lon, heading,
      speed)`, stale-gated; replaces the recorder's `gps_snap` at both radio
      call sites.
- [x] **`api/routes/memos.py`**: `POST /api/memos` · `PUT /<id>/audio`
      (container allowlist, 8 MB cap, `?duration_s=`, repeatable) ·
      `GET /api/memos` (newest first; optional inclusive `start`/`end`,
      `limit`, `before_id` keyset, `total` — one read for the map layer and the
      drawer list) · `GET /<id>` · `GET /<id>/audio` (Range) · `PATCH /<id>`
      (`title`/`notes`/`transcript`) · `DELETE /<id>`. No read selects the BLOB
      but the audio route. A hand-edited transcript is stored `done` /
      `transcript_model = 'manual'` — **the Phase 2 worker must skip it**; a
      fresh audio upload re-queues it.
- [x] **Drive button**: a floating 🎙 on the HUD's top-right corner — the HUD
      row itself has no width left on a phone — with its outcome line beside
      it. `stores/memo.svelte.ts` is the recorder (a singleton: leaving Drive
      stops and saves, an upload in flight carries on); `lib/memos.ts` holds
      the pure rules; the fetchers sit in `lib/api.ts` with the rest. The row
      is created at the press in parallel with `getUserMedia`, so a slow
      permission prompt cannot move the pin; a mic that never opens deletes
      the row. Upload retries 1 s → 30 s backoff on network/5xx, gives up on a
      4xx. The town ring treats the button as an obstacle.
- [x] Tests: `tests/test_memos_api.py`, `tests/test_fix.py`,
      `web/src/lib/memos.test.ts`; the button itself was driven end to end in
      headless Chrome with a fake microphone (record → save, retry, leave
      mid-capture, denied mic, the plain-http gate) at 360/412/1280 px.
- [x] Deployed: the table exists on the Pi and `/api/memos` answers on the
      https origin. No memo has been recorded there yet — the Phase 0 phone
      pass is the first real one.

## Phase 2 — Offline transcription (deployed 2026-12-23)

- [x] **`memos/transcribe.py`** — drains waiting memos one at a time: ffmpeg →
      transient 16 kHz WAV → decoded `duration_s` + `waveform`
      (`radio/waveform.py::wav_envelope`, moved out of the transmit plane) →
      `whisper-cli` → transcript. The envelope step needs only ffmpeg, so it
      also runs where whisper is absent and the transcript stays `pending`.
      A memo that cannot be decoded or transcribed is marked `failed` and the
      drain moves on (an undecodable one gets an empty `[]` envelope so it
      stops reading as waiting). **The reason goes to the journal, not a
      column**; `--retry-failed` re-queues. A transcript is written only while
      the memo is still `pending`, so a hand edit always wins.
- [x] **`gps-memo-transcribe.{service,timer}`** — a oneshot every minute,
      `Nice=10`, two whisper threads. `LogLevelMax=notice` keeps the idle
      firings out of the journal (verified: three firings, no lines) and
      `SyslogLevel=notice` lets the worker's one-line-per-memo output through.
      Enabled by hand on the Pi (`systemctl enable --now`).
- [x] **whisper.cpp install** (hand-built, outside the repo): v1.9.6, static
      `/mnt/nvme/whisper/whisper-cli` + `/mnt/nvme/whisper/ggml-base.en.bin`,
      paths in the unit as `GPS_WHISPER_BIN` / `GPS_WHISPER_MODEL`. Rebuild
      from the checkout kept beside them: `uvx cmake -B build-static
      -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF` then `--build
      build-static --target whisper-cli` (the Pi has no system cmake).
- [x] **Drive announces the transcript** — after a save the row is re-read
      every 5 s for up to 3 min and the first line replaces "Memo saved".
- First drain on the Pi: the seven test memos in 48 s (~6–8 s each on two
  threads), every transcript correct.
- [ ] **Hook block** — the timer has no block in the Pi's post-receive hook.
      An enabled timer survives the unit reinstall + `daemon-reload`, so
      nothing is broken; the other timers carry a re-assert block
      (`weather-fetch` is the enabled-gated form) and this one does not yet.
- [ ] A vocabulary `--prompt` (town names from the ring) — only if real
      memos show place names being misheard.
- Latency: up to ~75 s from stop to transcript (a minute's timer + ~13 s). A
  path unit firing the worker on upload would cut it to ~15 s; not built.

## Phase 3 — Review surface

- [ ] **Layer**: a `memos` entry in `layerRegistry.ts` (`group: 'van'`,
      `time: 'range'`, offered and default-on for `/map`; Drive stays passive on
      Map's set — L11) plus its `layerSync.svelte.ts` driver: fetch
      `GET /api/memos` for the selection window, paint pins, clear when off,
      status line in the Data layers row. `lib/memos.ts` owns the pure parts
      (row parse, pin GeoJSON) with Vitest cover, like `phone.ts`.
- [ ] **Pin tap → `MemoSheet.svelte`**, the `PlaceSheet` pattern (not the
      Inspect panel — that is window stats now): `WaveformPlayer` when the row
      has an envelope, plain `<audio>` otherwise; transcript, title/notes edit,
      delete, jump-to-time. A memo with no position has no pin and is reachable
      only from the list.
- [ ] **Memos list** in the annotations drawer (newest-first keyset paging like
      the radio log) — collapsed rows show the `WaveformStrip` + first
      transcript line; expanding one is the same sheet content.
- [ ] **Time strip**: memo ticks in `timestrip.ts` beside the annotation ticks
      (click-to-jump, same draw pass). The playhead is unaffected — a memo is an
      instant inside a `range` layer, not a frame.
- [ ] Home glance: today's memo count + the latest transcript line.

## Phase 4 — Hands-free + Pi-side capture (deferred until Phase 1 has road time)

- [ ] **Pi-side source**: USB mic in the cabin + a physical dash button (GPIO or
      a USB foot-switch) → the same `voice_memos` row via the same API, `source
      = 'pi'`. Removes the HTTPS dependency and every browser behaviour from
      the critical path. Hardware: a mic that tolerates road noise (cardioid,
      close to the driver).
- [ ] Browser VAD auto-stop (AnalyserNode RMS, tuned against highway noise).
- [ ] "Promote" actions: memo → range annotation; memo → place (depends on how
      user-authored rows survive the places re-import — check `places.md` first).

## Open items / notes

- **HTTPS-only capture** (VM1) — accepted for v1: the Chrome flag is the
  escape hatch on the laptop and (unverified) the phone. If it fails on the
  phone and a long off-grid stretch bites, pull Phase 4's Pi-side source forward.
- **Whisper model + CPU** — `base.en`, two threads, pending the real cabin
  clip (Phase 0). `small.en` ran the SoC to 75 °C over a four-minute pass; a
  burst of memos on a hot day is the case to watch if it is ever chosen.
- **Memo while parked at 1 Hz / no fix** — snap returns null lat/lon when
  stale; the row still records time, and the UI should say "no position".
- **A reload loses an unsent recording** — the blob lives in memory only. If
  the van's WiFi proves flaky enough to matter, park it in IndexedDB.
- **Pre-existing, found while fitting the button**: with a destination set,
  the HUD row overflows below ~412 px and the fullscreen button slides off
  the right edge.
- **Multiple phones** — any device on the LAN can record (no auth, trusted LAN);
  `source` could carry a device label later.

## Related

`.claude/modules/radio.md` (R8 recorder design — `gps_snap`, row-outlives-audio
precedent) · `.claude/modules/frontend.md` (Drive view, annotations drawer
pattern, Map chrome) · `.claude/modules/deploy.md` (enabled-gated units, timer
oneshots, hook restart matrix) · `tools/backup_db.py` (what the backup covers —
the reason for VM3).
