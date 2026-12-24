/**
 * Voice memos — the pure half of capture: what the browser can record, which
 * format to ask for, how an upload retries, and the strings the Drive button
 * shows. No DOM, no fetches, no stores (the recorder itself lives in
 * `stores/memo.svelte.ts`), so every rule here is Vitest-covered.
 *
 * Capture needs a secure context: `getUserMedia` exists on
 * `https://van.pmormr.com` and on localhost, and is absent on the plain-HTTP
 * fallback (plans/voice-memos-plan.md VM1).
 */

import type { Memo } from './api'

/** Hard cap on one memo; the recorder stops itself here. */
export const MEMO_MAX_MS = 60_000

/**
 * Bitrate asked of the recorder. Chrome's default is 128 kbit/s — music
 * quality, ~1 MB a minute; speech is clean at a quarter of it.
 */
export const MEMO_BITRATE = 32_000

/** Container/codec pairs to ask for, best first. Chrome takes the first. */
export const MEMO_MIME_PREFERENCE: readonly string[] = [
  'audio/webm;codecs=opus',
  'audio/webm',
  'audio/ogg;codecs=opus',
  'audio/mp4',
]

/** Longest wait between upload attempts. */
export const RETRY_MAX_MS = 30_000

/** How often a saved memo's row is re-read while its transcript is awaited. */
export const TRANSCRIPT_POLL_MS = 5_000

/**
 * How long to keep asking. The Pi's worker runs every minute and takes ~13 s a
 * memo, so a transcript normally lands well inside this; past it the memo is
 * still transcribed, just not announced.
 */
export const TRANSCRIPT_WAIT_MS = 180_000

/** Longest transcript excerpt shown on the Drive view. */
export const TRANSCRIPT_EXCERPT_CHARS = 90

/** Whether this page can record: yes, no because it is plain http, or no API. */
export type CaptureSupport = 'ok' | 'insecure' | 'unsupported'

/** The browser facts {@link captureSupport} decides from. */
export interface CaptureEnv {
  /** `window.isSecureContext`. */
  secure: boolean
  /** `navigator.mediaDevices.getUserMedia` exists. */
  mediaDevices: boolean
  /** `MediaRecorder` exists. */
  recorder: boolean
}

/**
 * Classify what the page can do. An insecure origin is reported as such even
 * though the APIs are also missing there — the fix (use https) differs from
 * a browser that simply has no recorder.
 */
export function captureSupport(env: CaptureEnv): CaptureSupport {
  if (!env.secure) return 'insecure'
  return env.mediaDevices && env.recorder ? 'ok' : 'unsupported'
}

/** Why the button cannot record, for its title and the tap notice; '' when it can. */
export function supportMessage(support: CaptureSupport): string {
  if (support === 'insecure') return 'Voice memos need the https address'
  if (support === 'unsupported') return 'This browser cannot record audio'
  return ''
}

/**
 * The first preferred format the recorder supports, or undefined to let the
 * browser choose its own default.
 *
 * Args:
 *   isSupported: `MediaRecorder.isTypeSupported`.
 */
export function pickMimeType(isSupported: (mime: string) => boolean): string | undefined {
  return MEMO_MIME_PREFERENCE.find((mime) => isSupported(mime))
}

/** Elapsed recording time as `m:ss`. */
export function fmtElapsed(ms: number): string {
  const total = Math.max(0, Math.floor(ms / 1000))
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`
}

/**
 * Wait before upload attempt `attempt + 1`: 1 s, doubling, capped at
 * {@link RETRY_MAX_MS}.
 *
 * Args:
 *   attempt: How many attempts have failed so far (1 = the first failure).
 */
export function retryDelayMs(attempt: number): number {
  return Math.min(RETRY_MAX_MS, 1000 * 2 ** Math.max(0, attempt - 1))
}

/**
 * Whether a failed upload is worth repeating. A network failure (no status)
 * and a server-side error are transient; any other 4xx is the server refusing
 * this upload — the memo is gone, the audio is too large or the wrong type —
 * and repeating it changes nothing.
 *
 * Args:
 *   status: The HTTP status, or null when the request never got a response.
 */
export function isRetryable(status: number | null): boolean {
  return status === null || status >= 500 || status === 408 || status === 429
}

/** Shorten text to `max` characters, breaking at a word and marking the cut. */
export function excerpt(text: string, max: number): string {
  if (text.length <= max) return text
  const cut = text.slice(0, max - 1)
  const space = cut.lastIndexOf(' ')
  return `${(space > max / 2 ? cut.slice(0, space) : cut).trimEnd()}…`
}

/**
 * What to tell the driver about a saved memo's transcript, or null while it
 * is still being worked on.
 *
 * Args:
 *   memo: The memo row as last read.
 */
export function transcriptNotice(
  memo: Pick<Memo, 'transcript' | 'transcript_state'>,
): { text: string; err: boolean } | null {
  if (memo.transcript_state === 'failed') return { text: 'Transcription failed', err: true }
  if (memo.transcript_state !== 'done') return null
  const text = (memo.transcript ?? '').trim()
  return text
    ? { text: `“${excerpt(text, TRANSCRIPT_EXCERPT_CHARS)}”`, err: false }
    : { text: 'No speech heard in that memo', err: false }
}

/** A `getUserMedia` rejection as a sentence a driver can act on. */
export function micErrorMessage(err: unknown): string {
  const name = err instanceof Error ? err.name : ''
  if (name === 'NotAllowedError' || name === 'SecurityError') {
    return 'Microphone blocked — allow it for this site'
  }
  if (name === 'NotFoundError' || name === 'OverconstrainedError') return 'No microphone found'
  if (name === 'NotReadableError') return 'Microphone is busy'
  return 'Could not open the microphone'
}
