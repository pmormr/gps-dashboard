"""Voice memos — spoken notes pinned to the van's position.

A memo is created in two requests so the *where* and *when* are never hostage
to the audio: ``POST /api/memos`` stamps server time and the latest raw fix the
instant capture starts, then ``PUT /api/memos/<id>/audio`` delivers the
recording once it stops. The row is useful on its own — a memo whose upload
never arrives still marks the spot, and a memo with no audio at all is the
same object.

Audio is stored as the capture source's original bytes (a BLOB, so it rides
the DB backup) and leaves only through the audio route; list and row reads
carry metadata and never touch the BLOB.
"""

from __future__ import annotations

import io
import json
import sqlite3
from typing import Any

from flask import Blueprint, Response, jsonify, request, send_file

from api.db import get_connection, now_canonical
from api.params import ErrorResponse, error, parse_limit, parse_time
from common.fix import snap_latest_fix

memos_bp = Blueprint('memos', __name__)

#: Upload ceiling. The capture cap is 60 s; Opus at the recorder's speech
#: bitrate is ~0.25 MB for that, and even a browser's 128 kbit/s default is
#: under 1 MB — this leaves room for a Pi-side source's uncompressed minute.
MAX_AUDIO_BYTES = 8 * 1024 * 1024

#: Container types an upload may declare (codec parameters are ignored).
ALLOWED_AUDIO_TYPES = frozenset({'audio/webm', 'audio/ogg', 'audio/mp4', 'audio/wav'})

#: File extension offered when a memo's audio is saved from the browser.
_EXTENSIONS = {'audio/webm': 'webm', 'audio/ogg': 'ogg', 'audio/mp4': 'm4a', 'audio/wav': 'wav'}

#: Longest ``source`` label accepted on create.
MAX_SOURCE_CHARS = 32

#: Fields a client may edit after the fact.
EDITABLE_FIELDS = frozenset({'title', 'notes', 'transcript'})

# Everything a client sees. The BLOB is never selected — has_audio reads only
# the record header.
_MEMO_COLUMNS = (
    'id, timestamp, lat, lon, heading, speed, source, duration_s, mime, waveform, '
    'transcript, transcript_state, transcript_model, title, notes, created_at, '
    'audio IS NOT NULL AS has_audio'
)


def _memo_json(row: sqlite3.Row) -> dict[str, Any]:
    """Shape one ``_MEMO_COLUMNS`` row for the client.

    Args:
        row: A row selected with ``_MEMO_COLUMNS``.

    Returns:
        The row as a dict, with ``has_audio`` as a bool and ``waveform``
        decoded from its JSON text to a list (or None).
    """
    return dict(row) | {
        'has_audio': bool(row['has_audio']),
        'waveform': json.loads(row['waveform']) if row['waveform'] else None,
    }


def _fetch(conn: sqlite3.Connection, memo_id: int) -> sqlite3.Row | None:
    """Read one memo's client-visible columns, or None when it does not exist."""
    row: sqlite3.Row | None = conn.execute(
        f'SELECT {_MEMO_COLUMNS} FROM voice_memos WHERE id = ?', (memo_id,)
    ).fetchone()
    return row


def _text_field(body: dict[str, Any], name: str) -> tuple[str | None, ErrorResponse | None]:
    """Read an optional string field from a JSON body.

    Args:
        body: The parsed JSON object.
        name: The field to read.

    Returns:
        ``(value, None)`` — the string, or None when the field is absent — or
        ``(None, error_response)`` when it is present but not a string.
    """
    if name not in body:
        return None, None
    value = body[name]
    if not isinstance(value, str):
        return None, error(f"'{name}' must be a string")
    return value, None


@memos_bp.post('/api/memos')
def create_memo() -> tuple[Response, int]:
    """Create a memo at the van's current position and the server's current time.

    Called the moment capture starts, before any audio exists. The position is
    the latest raw fix (NULL when stale or absent — the memo still records its
    time); the client's clock and location are never consulted. An optional
    JSON body may carry ``source`` (a capture-device label, default
    ``'browser'``), ``title`` and ``notes``.
    """
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return error('body must be a JSON object')
    fields: dict[str, str] = {}
    for name in ('source', 'title', 'notes'):
        value, err = _text_field(body, name)
        if err:
            return err
        if value is not None:
            fields[name] = value.strip()
    source = fields.get('source') or 'browser'
    if len(source) > MAX_SOURCE_CHARS:
        return error(f"'source' must be at most {MAX_SOURCE_CHARS} characters")

    conn = get_connection()
    fix = snap_latest_fix(conn)
    now = now_canonical()
    cursor = conn.execute(
        'INSERT INTO voice_memos '
        '(timestamp, lat, lon, heading, speed, source, title, notes, created_at) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (
            now,
            fix.lat,
            fix.lon,
            fix.heading,
            fix.speed,
            source,
            fields.get('title', ''),
            fields.get('notes', ''),
            now,
        ),
    )
    conn.commit()
    assert cursor.lastrowid is not None
    row = _fetch(conn, cursor.lastrowid)
    assert row is not None
    return jsonify(_memo_json(row)), 201


@memos_bp.put('/api/memos/<int:memo_id>/audio')
def put_memo_audio(memo_id: int) -> Response | ErrorResponse:
    """Attach (or replace) a memo's recording.

    The request body is the raw audio, its ``Content-Type`` one of
    :data:`ALLOWED_AUDIO_TYPES` (codec parameters allowed). ``duration_s`` — the
    capture's elapsed seconds as the client measured them — rides as a query
    param. The bytes are stored untouched and the memo is queued for
    transcription. Safe to retry: a repeat upload replaces the first.
    """
    mime = (request.mimetype or '').lower()
    if mime not in ALLOWED_AUDIO_TYPES:
        return error(f'unsupported audio type: {mime or "none"}', 415)
    if request.content_length is not None and request.content_length > MAX_AUDIO_BYTES:
        return error(f'audio exceeds {MAX_AUDIO_BYTES} bytes', 413)

    duration_s: float | None = None
    raw_duration = request.args.get('duration_s')
    if raw_duration is not None:
        try:
            duration_s = float(raw_duration)
        except ValueError:
            return error("'duration_s' must be a number")
        if not 0 <= duration_s < float('inf'):
            return error("'duration_s' must be a finite number >= 0")

    audio = request.get_data()
    if not audio:
        return error('empty audio body')
    if len(audio) > MAX_AUDIO_BYTES:
        return error(f'audio exceeds {MAX_AUDIO_BYTES} bytes', 413)

    conn = get_connection()
    updated = conn.execute(
        'UPDATE voice_memos SET audio = ?, mime = ?, duration_s = ?, waveform = NULL, '
        "transcript_state = 'pending' WHERE id = ?",
        (audio, request.content_type, duration_s, memo_id),
    ).rowcount
    conn.commit()
    if not updated:
        return error('Memo not found', 404)
    row = _fetch(conn, memo_id)
    assert row is not None
    return jsonify(_memo_json(row))


@memos_bp.get('/api/memos')
def list_memos() -> Response | ErrorResponse:
    """List memos, newest first.

    Query params, all optional: ``start`` / ``end`` — an inclusive time window
    on the memo's timestamp (the map layer's read); ``limit`` (default 200, max
    1000); ``before_id`` — rows with ``id`` below it, for keyset paging through
    the whole history (pass the last row's id). ``total`` counts every row in
    the window regardless of paging.
    """
    limit, err = parse_limit(request.args, default=200, maximum=1000)
    if err:
        return err
    where: list[str] = []
    params: list[str | int] = []
    for name, op in (('start', '>='), ('end', '<=')):
        raw = request.args.get(name)
        if raw:
            canonical, err = parse_time(raw, name)
            if err:
                return err
            assert canonical is not None
            where.append(f'timestamp {op} ?')
            params.append(canonical)

    before_raw = request.args.get('before_id')
    before_id: int | None = None
    if before_raw is not None:
        try:
            before_id = int(before_raw)
        except ValueError:
            return error("'before_id' must be an integer")

    conn = get_connection()
    total_sql = 'SELECT COUNT(*) FROM voice_memos'
    if where:
        total_sql += ' WHERE ' + ' AND '.join(where)
    total = conn.execute(total_sql, params).fetchone()[0]

    if before_id is not None:
        where.append('id < ?')
        params.append(before_id)
    sql = f'SELECT {_MEMO_COLUMNS} FROM voice_memos'
    if where:
        sql += ' WHERE ' + ' AND '.join(where)
    sql += ' ORDER BY id DESC LIMIT ?'
    memos = [_memo_json(r) for r in conn.execute(sql, [*params, limit]).fetchall()]
    return jsonify({'memos': memos, 'count': len(memos), 'total': total})


@memos_bp.get('/api/memos/<int:memo_id>')
def get_memo(memo_id: int) -> Response | ErrorResponse:
    """Return one memo's metadata — how a client watches a transcript arrive."""
    row = _fetch(get_connection(), memo_id)
    if row is None:
        return error('Memo not found', 404)
    return jsonify(_memo_json(row))


@memos_bp.get('/api/memos/<int:memo_id>/audio')
def get_memo_audio(memo_id: int) -> Response | ErrorResponse:
    """Serve a memo's recording as stored; 404 when the memo or its audio is absent.

    ``conditional=True`` gives Range support, which ``<audio>`` seeking needs.
    """
    row = (
        get_connection()
        .execute('SELECT mime, audio FROM voice_memos WHERE id = ?', (memo_id,))
        .fetchone()
    )
    if row is None or row['audio'] is None:
        return error('no audio for this memo', 404)
    base_type = str(row['mime']).split(';')[0].strip().lower()
    return send_file(
        io.BytesIO(row['audio']),
        mimetype=row['mime'],
        conditional=True,
        download_name=f'memo-{memo_id}.{_EXTENSIONS.get(base_type, "bin")}',
    )


@memos_bp.patch('/api/memos/<int:memo_id>')
def update_memo(memo_id: int) -> Response | ErrorResponse:
    """Edit a memo's ``title``, ``notes`` or ``transcript``.

    A hand-edited transcript is final: it is marked ``done`` with
    ``transcript_model = 'manual'`` so a later transcription pass leaves it be.
    """
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return error('body must be a JSON object')
    updates: dict[str, str] = {}
    for name in sorted(EDITABLE_FIELDS):
        value, err = _text_field(body, name)
        if err:
            return err
        if value is not None:
            updates[name] = value.strip()
    if not updates:
        return error('No valid fields to update')
    if 'transcript' in updates:
        updates |= {'transcript_state': 'done', 'transcript_model': 'manual'}

    conn = get_connection()
    set_clause = ', '.join(f'{column} = ?' for column in updates)
    updated = conn.execute(
        f'UPDATE voice_memos SET {set_clause} WHERE id = ?', (*updates.values(), memo_id)
    ).rowcount
    conn.commit()
    if not updated:
        return error('Memo not found', 404)
    row = _fetch(conn, memo_id)
    assert row is not None
    return jsonify(_memo_json(row))


@memos_bp.delete('/api/memos/<int:memo_id>')
def delete_memo(memo_id: int) -> tuple[str, int] | ErrorResponse:
    """Delete a memo and its audio."""
    conn = get_connection()
    deleted = conn.execute('DELETE FROM voice_memos WHERE id = ?', (memo_id,)).rowcount
    conn.commit()
    if not deleted:
        return error('Memo not found', 404)
    return '', 204
