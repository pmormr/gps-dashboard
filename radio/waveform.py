"""Transmission waveform envelope — pure record-time derivation.

The recorder already measures a per-block ``peak`` in :func:`radio.vox.block_energy`
and would otherwise throw the per-block detail away. This resamples that stream of
per-block peaks into a fixed-N compact envelope stored on the ``radio_transmissions``
row, so the log stays scannable and the player draws a waveform with zero WAV
re-decode — and the envelope survives the retention pruner that deletes WAVs but
keeps rows.

Encoding is **absolute** (cross-clip comparable), not per-clip normalized: each
bucket's peak maps through a fixed dBFS window to 0..255, so a quieter talker reads
shorter across the whole log. The window ceiling is 0 dBFS; the floor is
:data:`WAVEFORM_FLOOR_DBFS`, unit-tunable the way the gate's OPEN/CLOSE thresholds
are — the capture-path floor already moved once (USB ground isolator), so it isn't
frozen as a magic number.
"""

from __future__ import annotations

import array
import os
import wave
from collections.abc import Sequence
from pathlib import Path

from radio.vox import amplitude_dbfs, block_energy, rms_dbfs

#: Sub-windows measured per 100 ms VOX block. One whole-block peak would cap the
#: envelope's time resolution at the block cadence (~10 bars/s), too coarse for
#: the short transmissions that dominate the log; 10 sub-windows lift it to ~100/s.
WAVEFORM_SUBBLOCKS = 10

#: Buckets per stored envelope. At :data:`WAVEFORM_SUBBLOCKS` = 10 (~100 samples/s)
#: a capture up to ~9.6 s stays at full sub-window resolution; longer captures
#: resample down. Shorter captures yield fewer buckets — the renderer handles
#: variable length. ~960 ints ≈ 4 KB/row, trivial beside the MB-scale WAV.
WAVEFORM_BUCKETS = 960

#: dBFS mapped to 0 (bar floor); 0 dBFS maps to 255 (bar ceiling). Default −64 tracks
#: the isolator-era capture floor; env-overridable so it isn't a frozen magic number.
WAVEFORM_FLOOR_DBFS = float(os.environ.get('GPS_RADIO_WAVEFORM_FLOOR_DBFS', '-64'))


def _encode(peak: int) -> int:
    """Map one bucket's peak amplitude to a 0..255 bar height (absolute dBFS window).

    Args:
        peak: Linear S16 peak amplitude for the bucket (0..32768).

    Returns:
        Bar height 0..255: 0 dBFS → 255, at/below the floor → 0.
    """
    span = -WAVEFORM_FLOOR_DBFS
    frac = (amplitude_dbfs(float(peak)) - WAVEFORM_FLOOR_DBFS) / span
    return max(0, min(255, round(frac * 255)))


def block_subpeaks(block: bytes, k: int) -> list[int]:
    """Peak amplitude of each of ``k`` equal sub-windows of one S16_LE mono block.

    Sub-block sampling lifts the envelope's time resolution above the VOX block
    cadence (a single whole-block peak would cap it there). A trailing odd byte
    (torn read) is ignored; an empty block yields ``k`` zeros.

    Args:
        block: Raw little-endian signed-16-bit mono samples.
        k: Sub-windows to split the block into.

    Returns:
        ``k`` linear peak amplitudes (0..32768), in order.
    """
    samples = array.array('h')
    usable = len(block) - (len(block) % 2)
    samples.frombytes(block[:usable])
    m = len(samples)
    if m == 0:
        return [0] * k
    out: list[int] = []
    for i in range(k):
        window = samples[i * m // k : (i + 1) * m // k]
        out.append(max(max(window), -min(window)) if window else 0)
    return out


def build_envelope(peaks: Sequence[int], buckets: int) -> list[int]:
    """Resample per-block peaks to a fixed-N absolute-encoded bar envelope.

    Max-in-bin resample (peaks accumulate energy, so a max keeps transients) to at
    most ``buckets`` bars, then absolute-encode each bar to 0..255. A capture shorter
    than ``buckets`` blocks yields one bar per block (``< buckets``); the renderer
    handles the variable length rather than upsampling or padding.

    Args:
        peaks: One linear S16 peak amplitude per audio block, in order.
        buckets: Target bar count (the fixed N; :data:`WAVEFORM_BUCKETS`).

    Returns:
        ``min(buckets, len(peaks))`` bar heights, each 0..255; ``[]`` when empty.
    """
    n = min(buckets, len(peaks))
    if n <= 0:
        return []
    m = len(peaks)
    return [_encode(max(peaks[i * m // n : (i + 1) * m // n])) for i in range(n)]


def wav_envelope(path: Path) -> tuple[float, float, float, list[int]]:
    """Derive ``(duration_s, peak_dbfs, rms_dbfs, waveform)`` from a mono S16 WAV.

    The whole-file form of what the recorder does incrementally — the same
    per-block peak/energy and the same envelope builder — for audio that exists
    as a finished file: an operator transmission's clean source, a voice memo's
    decoded recording. Rows from any of them draw the same waveform strip.

    Args:
        path: A mono S16_LE WAV.

    Returns:
        Duration in seconds, whole-file peak/RMS in dBFS, and the 0..255 envelope.
    """
    with wave.open(str(path), 'rb') as w:
        n_frames = w.getnframes()
        rate = w.getframerate()
        raw = w.readframes(n_frames)
    block_bytes = max(2, int(rate * 0.1) * 2)  # 100 ms blocks, matching the recorder cadence
    peak = sq_sum = total = 0
    peaks: list[int] = []
    for i in range(0, len(raw), block_bytes):
        block = raw[i : i + block_bytes]
        sq, blk_peak, n = block_energy(block)
        sq_sum += sq
        peak = max(peak, blk_peak)
        total += n
        peaks.extend(block_subpeaks(block, WAVEFORM_SUBBLOCKS))
    duration = n_frames / rate if rate else 0.0
    return (
        duration,
        round(amplitude_dbfs(float(peak)), 1),
        round(rms_dbfs(sq_sum, total), 1),
        build_envelope(peaks, WAVEFORM_BUCKETS),
    )
