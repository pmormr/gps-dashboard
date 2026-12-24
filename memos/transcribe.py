"""Voice-memo post-processing — decode, measure, transcribe.

A memo arrives as whatever bytes the capture device produced (WebM/Opus from a
browser). This worker turns each one into the three things the review surface
needs and the browser could not be trusted to supply:

* the **decoded length** — the client's elapsed time is wall clock, and a
  capture suspended by a closed laptop lid reports the sleep as audio;
* a **waveform envelope**, the radio log's 0..255 bars, so the same player
  draws a memo;
* a **transcript**, from ``whisper.cpp`` running offline on the Pi.

One pass per memo: ffmpeg decodes to a transient 16 kHz mono WAV (whisper's
input format), the envelope and length come from that WAV, then
``whisper-cli`` reads it. The first two need only ffmpeg, so they also run
where whisper is not installed (a dev laptop) and the transcript simply stays
``pending`` there.

Run by ``gps-memo-transcribe.timer`` as a oneshot. Each run drains everything
waiting, one memo at a time, and a memo that cannot be decoded or transcribed
is marked ``failed`` and left — the queue never sticks on one bad recording.
The reason goes to the journal; ``--retry-failed`` re-queues them. A
transcript edited by hand is ``done`` already and is never touched.

Examples::

    # Pi (what the timer runs)
    GPS_DB_PATH=/mnt/nvme/data/gps_history.db python -m memos.transcribe

    # Dev: envelopes + lengths only, against a scratch DB
    uv run python -m memos.transcribe --db ./local.db
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import tempfile
import time
import wave
from collections.abc import Callable
from pathlib import Path

import api.db
from common.cli import run_cli
from radio.waveform import wav_envelope

WHISPER_BIN = Path(os.environ.get('GPS_WHISPER_BIN', '/mnt/nvme/whisper/whisper-cli'))
WHISPER_MODEL = Path(os.environ.get('GPS_WHISPER_MODEL', '/mnt/nvme/whisper/ggml-base.en.bin'))
#: Half the CM5's cores: a memo takes ~13 s instead of ~8 s, and the logger,
#: the processor and the web app keep the other half.
WHISPER_THREADS = int(os.environ.get('GPS_WHISPER_THREADS', '2'))

#: A 60 s memo decodes in well under a second; this only bounds a hung ffmpeg.
DECODE_TIMEOUT_S = 60.0
#: ``small.en`` on a full-length memo is about a minute; this bounds a hung run.
WHISPER_TIMEOUT_S = 600.0

#: What whisper.cpp prints for a stretch with no speech in it.
_BLANK_MARKER = '[BLANK_AUDIO]'

Decoder = Callable[[bytes, Path], None]
Transcriber = Callable[[Path], str]


class MemoError(Exception):
    """One memo could not be decoded or transcribed; the message is the reason."""


def _run(cmd: list[str], timeout: float) -> str:
    """Run a tool with no stdin, returning its stdout or raising :class:`MemoError`.

    ``stdin`` is closed on purpose: ffmpeg reads commands from an inherited
    stdin and will eat whatever is there.

    Args:
        cmd: The command and its arguments.
        timeout: Seconds before the tool is killed.

    Returns:
        The tool's standard output.

    Raises:
        MemoError: The tool is missing, timed out, or exited non-zero.
    """
    try:
        result = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout
        )
    except FileNotFoundError as exc:
        raise MemoError(f'{cmd[0]} not found') from exc
    except subprocess.TimeoutExpired as exc:
        raise MemoError(f'{Path(cmd[0]).name} timed out after {timeout:.0f} s') from exc
    if result.returncode != 0:
        tail = (result.stderr or result.stdout).strip().splitlines()[-1:] or ['no output']
        raise MemoError(f'{Path(cmd[0]).name} exited {result.returncode}: {tail[0]}')
    return result.stdout


def decode_to_wav(audio: bytes, wav: Path) -> None:
    """Decode a memo's stored bytes to a 16 kHz mono S16 WAV with ffmpeg.

    Args:
        audio: The recording as uploaded; ffmpeg probes the container itself.
        wav: Where to write the WAV.

    Raises:
        MemoError: ffmpeg is missing or could not decode the bytes.
    """
    source = wav.with_suffix('.src')
    source.write_bytes(audio)
    try:
        _run(
            ['ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', str(source)]
            + ['-ar', '16000', '-ac', '1', '-c:a', 'pcm_s16le', str(wav)],
            DECODE_TIMEOUT_S,
        )
    finally:
        source.unlink(missing_ok=True)


def clean_transcript(raw: str) -> str:
    """Normalise ``whisper-cli`` output to one line of text.

    Args:
        raw: The tool's stdout — one segment per line, padded, with
            ``[BLANK_AUDIO]`` standing in for silence.

    Returns:
        The text with silence markers dropped and whitespace collapsed; empty
        when nothing was said.
    """
    return ' '.join(raw.replace(_BLANK_MARKER, ' ').split())


def transcribe_wav(wav: Path) -> str:
    """Transcribe a 16 kHz mono WAV with ``whisper-cli``.

    Args:
        wav: The decoded recording.

    Returns:
        The transcript, cleaned by :func:`clean_transcript`.

    Raises:
        MemoError: whisper is missing, timed out, or failed.
    """
    return clean_transcript(
        _run(
            [str(WHISPER_BIN), '-m', str(WHISPER_MODEL), '-f', str(wav)]
            + ['-t', str(WHISPER_THREADS), '-nt', '-np'],
            WHISPER_TIMEOUT_S,
        )
    )


def whisper_available() -> bool:
    """Whether both the whisper binary and its model are installed here."""
    return WHISPER_BIN.is_file() and WHISPER_MODEL.is_file()


def model_label() -> str:
    """The model's short name for ``transcript_model`` (``ggml-base.en.bin`` → ``base.en``)."""
    return WHISPER_MODEL.stem.removeprefix('ggml-')


def waiting_ids(conn: sqlite3.Connection, transcribing: bool) -> list[int]:
    """Memos with work to do, oldest first.

    Args:
        conn: Open DB connection.
        transcribing: Whether this run can transcribe. When it cannot, a memo
            that already has its envelope is not waiting on anything doable.

    Returns:
        Ids of memos with audio that lack an envelope or — when transcribing —
        a transcript. Empty when the table does not exist yet.
    """
    try:
        rows = conn.execute(
            'SELECT id FROM voice_memos WHERE audio IS NOT NULL '
            "AND (waveform IS NULL OR (? AND transcript_state = 'pending')) ORDER BY id",
            (transcribing,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [int(r['id']) for r in rows]


def process_memo(
    conn: sqlite3.Connection,
    memo_id: int,
    workdir: Path,
    decode: Decoder = decode_to_wav,
    transcribe: Transcriber | None = transcribe_wav,
    model: str = '',
) -> str:
    """Decode one memo, store its envelope and length, and transcribe it.

    Each step commits on its own, so a transcription failure keeps the
    envelope. A transcript is only written while the memo is still
    ``pending`` — an edit made by hand during the run wins.

    Args:
        conn: Open DB connection.
        memo_id: The memo to process.
        workdir: Scratch directory for the transient WAV.
        decode: Bytes → WAV step (injectable for tests).
        transcribe: WAV → text step, or None to stop after the envelope.
        model: Label stored as ``transcript_model`` beside a transcript.

    Returns:
        What happened: ``'gone'`` (no such memo or no audio), ``'undecodable'``,
        ``'measured'`` (envelope only), ``'transcribed'`` or ``'failed'``.
    """
    row = conn.execute(
        'SELECT audio, transcript_state FROM voice_memos WHERE id = ?', (memo_id,)
    ).fetchone()
    if row is None or row['audio'] is None:
        return 'gone'

    wav = workdir / f'memo-{memo_id}.wav'
    try:
        try:
            decode(bytes(row['audio']), wav)
            duration_s, _, _, envelope = wav_envelope(wav)
        except (MemoError, OSError, EOFError, wave.Error) as exc:
            # An empty envelope marks "looked at, nothing to draw" so the memo
            # stops reading as waiting.
            conn.execute(
                "UPDATE voice_memos SET waveform = '[]', transcript_state = "
                "CASE transcript_state WHEN 'pending' THEN 'failed' ELSE transcript_state END "
                'WHERE id = ?',
                (memo_id,),
            )
            conn.commit()
            print(f'memo {memo_id}: cannot decode — {exc}', flush=True)
            return 'undecodable'

        conn.execute(
            'UPDATE voice_memos SET waveform = ?, duration_s = ? WHERE id = ?',
            (json.dumps(envelope), round(duration_s, 2), memo_id),
        )
        conn.commit()
        if transcribe is None or row['transcript_state'] != 'pending':
            print(f'memo {memo_id}: {duration_s:.1f} s, envelope stored', flush=True)
            return 'measured'

        started = time.monotonic()
        try:
            text = transcribe(wav)
        except MemoError as exc:
            conn.execute(
                "UPDATE voice_memos SET transcript_state = 'failed' "
                "WHERE id = ? AND transcript_state = 'pending'",
                (memo_id,),
            )
            conn.commit()
            print(f'memo {memo_id}: transcription failed — {exc}', flush=True)
            return 'failed'
        conn.execute(
            "UPDATE voice_memos SET transcript = ?, transcript_state = 'done', "
            "transcript_model = ? WHERE id = ? AND transcript_state = 'pending'",
            (text, model, memo_id),
        )
        conn.commit()
        took = time.monotonic() - started
        print(
            f'memo {memo_id}: {duration_s:.1f} s, transcribed in {took:.1f} s ({model})',
            flush=True,
        )
        return 'transcribed'
    finally:
        wav.unlink(missing_ok=True)


def drain(conn: sqlite3.Connection, decode: Decoder = decode_to_wav) -> dict[str, int]:
    """Process every waiting memo once.

    Args:
        conn: Open DB connection.
        decode: Bytes → WAV step (injectable for tests).

    Returns:
        Outcome counts keyed by :func:`process_memo`'s return values; empty
        when nothing was waiting.
    """
    transcribing = whisper_available()
    counts: dict[str, int] = {}
    ids = waiting_ids(conn, transcribing)
    if not ids:
        return counts
    with tempfile.TemporaryDirectory(prefix='gps-memos-') as tmp:
        for memo_id in ids:
            outcome = process_memo(
                conn,
                memo_id,
                Path(tmp),
                decode=decode,
                transcribe=transcribe_wav if transcribing else None,
                model=model_label(),
            )
            counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def retry_failed(conn: sqlite3.Connection) -> int:
    """Re-queue every memo whose transcription failed.

    Args:
        conn: Open DB connection.

    Returns:
        How many memos went back to ``pending``.
    """
    count = conn.execute(
        "UPDATE voice_memos SET transcript_state = 'pending' "
        "WHERE transcript_state = 'failed' AND audio IS NOT NULL"
    ).rowcount
    conn.commit()
    return count


def main() -> int:
    """Drain the queue once; with ``--retry-failed``, re-queue failures first."""
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--db', help='SQLite DB path (default: GPS_DB_PATH)')
    parser.add_argument(
        '--retry-failed', action='store_true', help='re-queue failed transcriptions first'
    )
    args = parser.parse_args()
    api.db.apply_path_overrides(args.db)
    conn = api.db.get_connection()
    try:
        if args.retry_failed:
            print(f're-queued {retry_failed(conn)} failed memo(s)', flush=True)
        counts = drain(conn)
    finally:
        conn.close()
    if counts and not whisper_available():
        print(f'whisper not installed ({WHISPER_BIN}) — transcripts stay pending', flush=True)
    return 0


if __name__ == '__main__':
    run_cli(main)
