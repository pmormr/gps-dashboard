import { describe, expect, it } from 'vitest'

import {
  captureSupport,
  excerpt,
  fmtElapsed,
  isRetryable,
  MEMO_MIME_PREFERENCE,
  micErrorMessage,
  pickMimeType,
  RETRY_MAX_MS,
  retryDelayMs,
  supportMessage,
  transcriptNotice,
} from './memos'

/** A DOMException-shaped error with the given name. */
function named(name: string): Error {
  const err = new Error('x')
  err.name = name
  return err
}

describe('captureSupport', () => {
  it('is ok only with a secure context and both APIs', () => {
    expect(captureSupport({ secure: true, mediaDevices: true, recorder: true })).toBe('ok')
  })

  it('reports an insecure origin ahead of the missing APIs', () => {
    expect(captureSupport({ secure: false, mediaDevices: false, recorder: false })).toBe('insecure')
    expect(captureSupport({ secure: false, mediaDevices: true, recorder: true })).toBe('insecure')
  })

  it('is unsupported when either API is missing on a secure origin', () => {
    expect(captureSupport({ secure: true, mediaDevices: false, recorder: true })).toBe('unsupported')
    expect(captureSupport({ secure: true, mediaDevices: true, recorder: false })).toBe('unsupported')
  })

  it('has a message for every non-ok state and none for ok', () => {
    expect(supportMessage('ok')).toBe('')
    expect(supportMessage('insecure')).toMatch(/https/)
    expect(supportMessage('unsupported')).not.toBe('')
  })
})

describe('pickMimeType', () => {
  it('takes the first preference when everything is supported', () => {
    expect(pickMimeType(() => true)).toBe('audio/webm;codecs=opus')
  })

  it('falls through to the first supported entry', () => {
    expect(pickMimeType((m) => m.startsWith('audio/mp4'))).toBe('audio/mp4')
    expect(pickMimeType((m) => m === 'audio/webm')).toBe('audio/webm')
  })

  it('is undefined when nothing is supported, so the browser picks', () => {
    expect(pickMimeType(() => false)).toBeUndefined()
  })

  it('only asks for containers the server accepts', () => {
    const accepted = ['audio/webm', 'audio/ogg', 'audio/mp4', 'audio/wav']
    for (const mime of MEMO_MIME_PREFERENCE) expect(accepted).toContain(mime.split(';')[0])
  })
})

describe('fmtElapsed', () => {
  it('formats minutes and zero-padded seconds, flooring', () => {
    expect(fmtElapsed(0)).toBe('0:00')
    expect(fmtElapsed(7_900)).toBe('0:07')
    expect(fmtElapsed(59_999)).toBe('0:59')
    expect(fmtElapsed(60_000)).toBe('1:00')
    expect(fmtElapsed(-5)).toBe('0:00')
  })
})

describe('retryDelayMs', () => {
  it('doubles from one second and caps', () => {
    expect([1, 2, 3, 4, 5].map(retryDelayMs)).toEqual([1000, 2000, 4000, 8000, 16000])
    expect(retryDelayMs(6)).toBe(RETRY_MAX_MS)
    expect(retryDelayMs(50)).toBe(RETRY_MAX_MS)
  })

  it('treats a non-positive attempt as the first', () => {
    expect(retryDelayMs(0)).toBe(1000)
  })
})

describe('isRetryable', () => {
  it('retries network failures, server errors and throttling', () => {
    for (const status of [null, 500, 502, 503, 408, 429]) expect(isRetryable(status)).toBe(true)
  })

  it('gives up when the server refuses the upload', () => {
    for (const status of [400, 404, 413, 415]) expect(isRetryable(status)).toBe(false)
  })
})

describe('micErrorMessage', () => {
  it('names a denied permission, a missing mic and a busy one', () => {
    expect(micErrorMessage(named('NotAllowedError'))).toMatch(/blocked/)
    expect(micErrorMessage(named('NotFoundError'))).toMatch(/No microphone/)
    expect(micErrorMessage(named('NotReadableError'))).toMatch(/busy/)
  })

  it('falls back for anything else', () => {
    expect(micErrorMessage('boom')).toBe('Could not open the microphone')
    expect(micErrorMessage(named('AbortError'))).toBe('Could not open the microphone')
  })
})

describe('excerpt', () => {
  it('leaves short text alone', () => {
    expect(excerpt('red awning', 90)).toBe('red awning')
  })

  it('cuts at a word boundary and marks it', () => {
    const out = excerpt('a wide gravel pullout just past mile marker 42', 24)
    expect(out).toBe('a wide gravel pullout…')
    expect(out.length).toBeLessThanOrEqual(24)
  })

  it('hard-cuts a single long word', () => {
    expect(excerpt('x'.repeat(50), 10)).toBe(`${'x'.repeat(9)}…`)
  })
})

describe('transcriptNotice', () => {
  it('is null until the worker has finished', () => {
    expect(transcriptNotice({ transcript: null, transcript_state: 'pending' })).toBeNull()
    expect(transcriptNotice({ transcript: null, transcript_state: 'none' })).toBeNull()
  })

  it('quotes a finished transcript', () => {
    expect(transcriptNotice({ transcript: ' Testing voice memo. ', transcript_state: 'done' })).toEqual({
      text: '“Testing voice memo.”',
      err: false,
    })
  })

  it('says so when nothing was said', () => {
    expect(transcriptNotice({ transcript: '', transcript_state: 'done' })?.text).toMatch(/No speech/)
    expect(transcriptNotice({ transcript: null, transcript_state: 'done' })?.err).toBe(false)
  })

  it('reports a failure as an error', () => {
    expect(transcriptNotice({ transcript: null, transcript_state: 'failed' })).toEqual({
      text: 'Transcription failed',
      err: true,
    })
  })
})
