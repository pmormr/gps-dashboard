import { describe, expect, it } from 'vitest'

import {
  captureSupport,
  fmtElapsed,
  isRetryable,
  MEMO_MIME_PREFERENCE,
  micErrorMessage,
  pickMimeType,
  RETRY_MAX_MS,
  retryDelayMs,
  supportMessage,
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
