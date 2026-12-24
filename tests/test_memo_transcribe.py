"""Voice-memo worker tests — queue selection, per-memo outcomes, failure isolation.

The decode and transcribe steps are injected, so most cases need neither
ffmpeg nor whisper; one test runs the real ffmpeg decode (skipped where ffmpeg
is absent) and one drives a stand-in ``whisper-cli`` script through the real
subprocess path.
"""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import stat
import wave
from array import array
from collections.abc import Iterator
from pathlib import Path

import pytest

import memos.transcribe as worker
from api.db import init_db, now_canonical
from memos.transcribe import MemoError, clean_transcript, process_memo, retry_failed, waiting_ids


def _wav_bytes(seconds: float = 1.0, rate: int = 16000) -> bytes:
    """A mono S16 WAV of a constant-amplitude square wave."""
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(array('h', [8000, -8000] * int(seconds * rate / 2)).tobytes())
    return buf.getvalue()


def _fake_decode(audio: bytes, wav: Path) -> None:
    """Stand-in decoder: the stored bytes already are the WAV."""
    wav.write_bytes(audio)


def _broken_decode(audio: bytes, wav: Path) -> None:
    """Stand-in decoder that always fails."""
    raise MemoError('ffmpeg exited 1: Invalid data found')


@pytest.fixture
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sqlite3.Connection]:
    """An initialised throwaway DB connection."""
    import api.db as db

    monkeypatch.setattr(db, 'DB_PATH', tmp_path / 'test.db')
    c = db.get_connection()
    init_db(c)
    yield c
    c.close()


def _memo(
    conn: sqlite3.Connection,
    audio: bytes | None = None,
    state: str = 'pending',
    waveform: str | None = None,
    duration_s: float | None = 99.0,
) -> int:
    """Insert a memo and return its id."""
    now = now_canonical()
    cursor = conn.execute(
        'INSERT INTO voice_memos (timestamp, created_at, audio, mime, transcript_state, '
        'waveform, duration_s) VALUES (?, ?, ?, ?, ?, ?, ?)',
        (now, now, audio, 'audio/wav', state, waveform, duration_s),
    )
    conn.commit()
    assert cursor.lastrowid is not None
    return cursor.lastrowid


def _row(conn: sqlite3.Connection, memo_id: int) -> sqlite3.Row:
    """Read back the columns the worker writes."""
    row: sqlite3.Row = conn.execute(
        'SELECT waveform, duration_s, transcript, transcript_state, transcript_model '
        'FROM voice_memos WHERE id = ?',
        (memo_id,),
    ).fetchone()
    return row


# --- pure ------------------------------------------------------------------


def test_clean_transcript_collapses_segments_and_drops_silence() -> None:
    assert clean_transcript(' Testing voice memo.\n There is  noise.\n') == (
        'Testing voice memo. There is noise.'
    )
    assert clean_transcript(' [BLANK_AUDIO]\n') == ''
    assert clean_transcript('[BLANK_AUDIO] Hello. [BLANK_AUDIO]') == 'Hello.'
    assert clean_transcript('') == ''


def test_model_label_strips_the_ggml_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, 'WHISPER_MODEL', Path('/x/ggml-base.en.bin'))
    assert worker.model_label() == 'base.en'


# --- queue selection -------------------------------------------------------


def test_waiting_ids_when_transcribing(conn: sqlite3.Connection) -> None:
    pending = _memo(conn, b'a')
    measured_pending = _memo(conn, b'a', waveform='[1]')
    done_no_envelope = _memo(conn, b'a', state='done')
    _memo(conn, b'a', state='done', waveform='[1]')
    _memo(conn, None, state='none')
    _memo(conn, b'a', state='failed', waveform='[]')
    assert waiting_ids(conn, transcribing=True) == [pending, measured_pending, done_no_envelope]


def test_waiting_ids_without_whisper_skips_measured_memos(conn: sqlite3.Connection) -> None:
    pending = _memo(conn, b'a')
    _memo(conn, b'a', waveform='[1]')
    assert waiting_ids(conn, transcribing=False) == [pending]


def test_waiting_ids_without_the_table(tmp_path: Path) -> None:
    bare = sqlite3.connect(tmp_path / 'bare.db')
    bare.row_factory = sqlite3.Row
    assert waiting_ids(bare, transcribing=True) == []


# --- one memo --------------------------------------------------------------


def test_transcribed_memo_gets_envelope_length_and_text(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    memo_id = _memo(conn, _wav_bytes(2.5))
    outcome = process_memo(
        conn, memo_id, tmp_path, decode=_fake_decode, transcribe=lambda _: 'red awning', model='m'
    )
    row = _row(conn, memo_id)
    assert outcome == 'transcribed'
    assert row['duration_s'] == 2.5  # the decoded length replaces the client's 99 s
    assert len(json.loads(row['waveform'])) == 250
    assert (row['transcript'], row['transcript_state'], row['transcript_model']) == (
        'red awning',
        'done',
        'm',
    )
    assert not list(tmp_path.glob('memo-*'))  # the transient WAV is gone


def test_without_a_transcriber_only_measures(conn: sqlite3.Connection, tmp_path: Path) -> None:
    memo_id = _memo(conn, _wav_bytes())
    assert process_memo(conn, memo_id, tmp_path, decode=_fake_decode, transcribe=None) == 'measured'
    row = _row(conn, memo_id)
    assert row['transcript_state'] == 'pending' and row['transcript'] is None
    assert json.loads(row['waveform'])


def test_hand_edited_transcript_is_left_alone(conn: sqlite3.Connection, tmp_path: Path) -> None:
    memo_id = _memo(conn, _wav_bytes(), state='done')
    conn.execute("UPDATE voice_memos SET transcript = 'typed' WHERE id = ?", (memo_id,))

    def explode(_: Path) -> str:
        raise AssertionError('must not transcribe a memo that is not pending')

    assert process_memo(conn, memo_id, tmp_path, _fake_decode, explode) == 'measured'
    assert _row(conn, memo_id)['transcript'] == 'typed'


def test_edit_made_during_the_run_wins(conn: sqlite3.Connection, tmp_path: Path) -> None:
    memo_id = _memo(conn, _wav_bytes())

    def slow(_: Path) -> str:
        conn.execute(
            "UPDATE voice_memos SET transcript = 'typed', transcript_state = 'done', "
            "transcript_model = 'manual' WHERE id = ?",
            (memo_id,),
        )
        return 'from whisper'

    process_memo(conn, memo_id, tmp_path, _fake_decode, slow, 'm')
    row = _row(conn, memo_id)
    assert (row['transcript'], row['transcript_model']) == ('typed', 'manual')


def test_undecodable_memo_fails_and_stops_waiting(conn: sqlite3.Connection, tmp_path: Path) -> None:
    memo_id = _memo(conn, b'not audio')
    assert process_memo(conn, memo_id, tmp_path, decode=_broken_decode) == 'undecodable'
    row = _row(conn, memo_id)
    assert (row['waveform'], row['transcript_state']) == ('[]', 'failed')
    assert waiting_ids(conn, transcribing=True) == []


def test_corrupt_wav_from_the_decoder_is_undecodable(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    memo_id = _memo(conn, b'RIFFjunk')
    assert process_memo(conn, memo_id, tmp_path, decode=_fake_decode) == 'undecodable'


def test_transcription_failure_keeps_the_envelope(conn: sqlite3.Connection, tmp_path: Path) -> None:
    memo_id = _memo(conn, _wav_bytes())

    def fail(_: Path) -> str:
        raise MemoError('whisper-cli timed out after 600 s')

    assert process_memo(conn, memo_id, tmp_path, _fake_decode, fail) == 'failed'
    row = _row(conn, memo_id)
    assert row['transcript_state'] == 'failed'
    assert json.loads(row['waveform'])
    assert waiting_ids(conn, transcribing=True) == []


def test_missing_memo_or_audio_is_gone(conn: sqlite3.Connection, tmp_path: Path) -> None:
    assert process_memo(conn, 999, tmp_path) == 'gone'
    assert process_memo(conn, _memo(conn, None, state='none'), tmp_path) == 'gone'


def test_retry_failed_requeues_only_failures_with_audio(conn: sqlite3.Connection) -> None:
    failed = _memo(conn, b'a', state='failed', waveform='[]')
    done = _memo(conn, b'a', state='done', waveform='[1]')
    assert retry_failed(conn) == 1
    assert _row(conn, failed)['transcript_state'] == 'pending'
    assert _row(conn, done)['transcript_state'] == 'done'


# --- the drain, through real subprocesses ----------------------------------


def _fake_whisper(path: Path, body: str) -> Path:
    """Write an executable stand-in for ``whisper-cli``."""
    path.write_text(f'#!/bin/sh\n{body}\n')
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_drain_isolates_a_bad_memo(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = tmp_path / 'ggml-base.en.bin'
    model.write_bytes(b'x')
    monkeypatch.setattr(worker, 'WHISPER_MODEL', model)
    monkeypatch.setattr(
        worker, 'WHISPER_BIN', _fake_whisper(tmp_path / 'whisper-cli', 'echo " Hello  there."')
    )
    good, bad, also_good = (
        _memo(conn, _wav_bytes()),
        _memo(conn, b'junk'),
        _memo(conn, _wav_bytes()),
    )
    assert worker.drain(conn, decode=_fake_decode) == {'transcribed': 2, 'undecodable': 1}
    assert _row(conn, good)['transcript'] == 'Hello there.'
    assert _row(conn, good)['transcript_model'] == 'base.en'
    assert _row(conn, bad)['transcript_state'] == 'failed'
    assert _row(conn, also_good)['transcript_state'] == 'done'
    assert worker.drain(conn) == {}


def test_drain_without_whisper_measures_and_leaves_pending(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, 'WHISPER_BIN', tmp_path / 'absent')
    memo_id = _memo(conn, _wav_bytes())
    assert worker.drain(conn, decode=_fake_decode) == {'measured': 1}
    assert _row(conn, memo_id)['transcript_state'] == 'pending'
    assert worker.drain(conn) == {}


def test_whisper_nonzero_exit_is_a_memo_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        worker,
        'WHISPER_BIN',
        _fake_whisper(tmp_path / 'whisper-cli', 'echo "bad model" >&2; exit 3'),
    )
    with pytest.raises(MemoError, match='exited 3: bad model'):
        worker.transcribe_wav(tmp_path / 'x.wav')


def test_missing_whisper_binary_is_a_memo_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, 'WHISPER_BIN', tmp_path / 'absent')
    with pytest.raises(MemoError, match='not found'):
        worker.transcribe_wav(tmp_path / 'x.wav')


@pytest.mark.skipif(shutil.which('ffmpeg') is None, reason='ffmpeg not installed')
def test_real_ffmpeg_decodes_to_16k_mono(tmp_path: Path) -> None:
    out = tmp_path / 'out.wav'
    worker.decode_to_wav(_wav_bytes(1.0, rate=48000), out)
    with wave.open(str(out), 'rb') as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2)
        assert w.getnframes() == pytest.approx(16000, abs=200)
    assert not (tmp_path / 'out.src').exists()


@pytest.mark.skipif(shutil.which('ffmpeg') is None, reason='ffmpeg not installed')
def test_real_ffmpeg_rejects_garbage(tmp_path: Path) -> None:
    with pytest.raises(MemoError, match='ffmpeg exited'):
        worker.decode_to_wav(b'definitely not audio', tmp_path / 'out.wav')
