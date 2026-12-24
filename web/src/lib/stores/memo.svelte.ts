/**
 * The voice-memo recorder — a module singleton, so an upload still in flight
 * (or waiting to retry) survives leaving the Drive view.
 *
 * One tap starts a memo and the next stops it; the recorder stops itself at
 * `MEMO_MAX_MS`. The memo row is created the instant the button is pressed —
 * the server stamps its own clock and the van's GPS onto it — in parallel
 * with opening the microphone, so a slow permission prompt cannot move the
 * pin. The recording is uploaded when capture stops; the blob stays in memory
 * and the upload repeats, backing off, until the server takes it or refuses
 * it outright. A reload loses a blob that has not landed. Once saved, the
 * memo's row is polled until the Pi's worker has transcribed it and the first
 * line of the transcript is shown.
 *
 * The rules (format choice, retry timing, what is retryable, the messages)
 * are pure and live in `lib/memos.ts`.
 */

import { createMemo, deleteMemo, getMemo, HttpError, type Memo, putMemoAudio } from '../api'
import { errMsg } from '../errors'
import {
  type CaptureSupport,
  captureSupport,
  isRetryable,
  MEMO_BITRATE,
  MEMO_MAX_MS,
  micErrorMessage,
  pickMimeType,
  retryDelayMs,
  supportMessage,
  TRANSCRIPT_POLL_MS,
  TRANSCRIPT_WAIT_MS,
  transcriptNotice,
} from '../memos'

/** Idle, opening the mic and creating the row, or capturing. */
export type MemoPhase = 'idle' | 'starting' | 'recording'

/** A transient line for the view to show. */
export interface MemoNotice {
  text: string
  err: boolean
}

/** How long a notice stays up. */
const NOTICE_MS = 4000

/** A transcript is something to read, so it stays up longer. */
const TRANSCRIPT_NOTICE_MS = 9000

/** How often the elapsed counter ticks while recording. */
const ELAPSED_TICK_MS = 200

/** What this page can record, read once — it cannot change without a reload. */
function detectSupport(): CaptureSupport {
  return captureSupport({
    secure: typeof window !== 'undefined' && window.isSecureContext,
    mediaDevices:
      typeof navigator !== 'undefined' &&
      typeof navigator.mediaDevices?.getUserMedia === 'function',
    recorder: typeof MediaRecorder !== 'undefined',
  })
}

class MemoStore {
  readonly support: CaptureSupport = detectSupport()
  phase = $state<MemoPhase>('idle')
  /** Milliseconds captured so far; meaningful while recording. */
  elapsedMs = $state(0)
  /** Recordings not yet accepted by the server (uploading or waiting to retry). */
  uploading = $state(0)
  notice = $state<MemoNotice | null>(null)

  #recorder: MediaRecorder | null = null
  #elapsedTimer: ReturnType<typeof setInterval> | undefined
  #capTimer: ReturnType<typeof setTimeout> | undefined
  #noticeTimer: ReturnType<typeof setTimeout> | undefined

  /** The button's one action: start when idle, stop when recording. */
  toggle(): void {
    if (this.phase === 'recording') this.stop()
    else if (this.phase === 'idle') void this.#start()
  }

  /** Stop capturing; the recording is then uploaded. No-op unless recording. */
  stop(): void {
    if (this.#recorder?.state === 'recording') this.#recorder.stop()
  }

  #notify(text: string, err = false, ms = NOTICE_MS): void {
    this.notice = { text, err }
    clearTimeout(this.#noticeTimer)
    this.#noticeTimer = setTimeout(() => {
      this.notice = null
    }, ms)
  }

  async #start(): Promise<void> {
    if (this.support !== 'ok') {
      this.#notify(supportMessage(this.support), true)
      return
    }
    this.phase = 'starting'
    const [created, opened] = await Promise.allSettled([
      createMemo(),
      navigator.mediaDevices.getUserMedia({ audio: true }),
    ])
    if (created.status === 'rejected' || opened.status === 'rejected') {
      if (opened.status === 'fulfilled') stopTracks(opened.value)
      // A row with nothing said into it is clutter, not a memo.
      if (created.status === 'fulfilled') void deleteMemo(created.value.id).catch(() => {})
      this.phase = 'idle'
      this.#notify(
        opened.status === 'rejected'
          ? micErrorMessage(opened.reason)
          : `Memo not started: ${errMsg((created as PromiseRejectedResult).reason)}`,
        true,
      )
      return
    }
    this.#record(created.value, opened.value)
  }

  #record(memo: Memo, stream: MediaStream): void {
    const mimeType = pickMimeType((mime) => MediaRecorder.isTypeSupported(mime))
    let recorder: MediaRecorder
    try {
      recorder = new MediaRecorder(stream, { mimeType, audioBitsPerSecond: MEMO_BITRATE })
    } catch (err) {
      stopTracks(stream)
      void deleteMemo(memo.id).catch(() => {})
      this.phase = 'idle'
      this.#notify(`Could not record: ${errMsg(err)}`, true)
      return
    }
    const chunks: Blob[] = []
    const startedAt = performance.now()
    recorder.ondataavailable = (event) => {
      if (event.data.size > 0) chunks.push(event.data)
    }
    recorder.onstop = () => {
      const durationS = (performance.now() - startedAt) / 1000
      stopTracks(stream)
      clearInterval(this.#elapsedTimer)
      clearTimeout(this.#capTimer)
      this.#recorder = null
      this.phase = 'idle'
      // The recorder only reports its real type once it has started.
      const blob = new Blob(chunks, { type: recorder.mimeType || mimeType || '' })
      if (blob.size === 0) {
        this.#notify('No audio captured — the memo marks the spot only', true)
        return
      }
      void this.#upload(memo.id, blob, durationS)
    }
    this.#recorder = recorder
    this.elapsedMs = 0
    recorder.start()
    this.phase = 'recording'
    this.#elapsedTimer = setInterval(() => {
      this.elapsedMs = performance.now() - startedAt
    }, ELAPSED_TICK_MS)
    this.#capTimer = setTimeout(() => this.stop(), MEMO_MAX_MS)
  }

  async #upload(id: number, blob: Blob, durationS: number): Promise<void> {
    this.uploading += 1
    try {
      for (let attempt = 1; ; attempt += 1) {
        try {
          await putMemoAudio(id, blob, durationS)
          this.#notify('Memo saved')
          void this.#announceTranscript(id)
          return
        } catch (err) {
          if (!isRetryable(err instanceof HttpError ? err.status : null)) {
            this.#notify(`Memo audio rejected: ${errMsg(err)}`, true)
            return
          }
          if (attempt === 1) this.#notify('Upload failed — retrying', true)
          await new Promise((resolve) => setTimeout(resolve, retryDelayMs(attempt)))
        }
      }
    } finally {
      this.uploading -= 1
    }
  }

  /**
   * Re-read a saved memo until the Pi has transcribed it, then show what it
   * heard — the driver's check that the note said what they meant. Gives up
   * quietly: the transcript still lands, it just is not announced.
   */
  async #announceTranscript(id: number): Promise<void> {
    const deadline = performance.now() + TRANSCRIPT_WAIT_MS
    while (performance.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, TRANSCRIPT_POLL_MS))
      const row = await getMemo(id).catch(() => null)
      const notice = row && transcriptNotice(row)
      if (notice) {
        this.#notify(notice.text, notice.err, TRANSCRIPT_NOTICE_MS)
        return
      }
    }
  }
}

/** Release the microphone. */
function stopTracks(stream: MediaStream): void {
  for (const track of stream.getTracks()) track.stop()
}

export const memo = new MemoStore()
