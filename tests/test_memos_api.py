"""Voice-memo route tests — two-phase create, upload guards, playback, edit, delete."""

from __future__ import annotations

from typing import Any

from flask.testing import FlaskClient

import api.db as db
from api.db import now_canonical
from api.routes import memos

WEBM = 'audio/webm;codecs=opus'
AUDIO = bytes(range(256)) * 4


def _fix(timestamp: str, **cols: float) -> None:
    """Insert one raw fix at 39.7, -105.2 with any extra columns given."""
    names = ['timestamp', 'lat', 'lon', 'mode', *cols]
    conn = db.get_connection()
    conn.execute(
        f'INSERT INTO gps_points ({", ".join(names)}) VALUES ({", ".join("?" * len(names))})',
        [timestamp, 39.7, -105.2, 3, *cols.values()],
    )
    conn.commit()
    conn.close()


def _create(client: FlaskClient, **body: Any) -> dict[str, Any]:
    """Create a memo and return its JSON row."""
    resp = client.post('/api/memos', json=body or None)
    assert resp.status_code == 201, resp.get_data(as_text=True)
    row: dict[str, Any] = resp.get_json()
    return row


def _upload(client: FlaskClient, memo_id: int, data: bytes = AUDIO, **kwargs: Any) -> Any:
    """PUT audio onto a memo, defaulting to a WebM/Opus content type."""
    kwargs.setdefault('content_type', WEBM)
    return client.put(f'/api/memos/{memo_id}/audio', data=data, **kwargs)


# --- create ---------------------------------------------------------------


def test_create_snaps_the_latest_fix(client: FlaskClient) -> None:
    _fix(now_canonical(), track=271.5, speed=24.6)
    memo = _create(client)
    assert (memo['lat'], memo['lon']) == (39.7, -105.2)
    assert (memo['heading'], memo['speed']) == (271.5, 24.6)
    assert memo['source'] == 'browser'
    assert memo['has_audio'] is False
    assert memo['transcript_state'] == 'none'
    assert memo['timestamp'] == memo['created_at']
    assert memo['timestamp'].endswith('Z') and len(memo['timestamp']) == 24


def test_create_with_stale_fix_has_no_position(client: FlaskClient) -> None:
    _fix('2020-01-01T00:00:00.000Z', track=90.0, speed=3.0)
    memo = _create(client)
    assert memo['lat'] is None and memo['lon'] is None
    assert memo['heading'] is None and memo['speed'] is None
    assert memo['timestamp'] > '2026'


def test_create_with_no_fix_at_all(client: FlaskClient) -> None:
    assert _create(client)['lat'] is None


def test_create_accepts_source_title_notes(client: FlaskClient) -> None:
    memo = _create(client, source=' pi ', title='Old bridge', notes='1928 plaque')
    assert (memo['source'], memo['title'], memo['notes']) == ('pi', 'Old bridge', '1928 plaque')


def test_create_rejects_bad_fields(client: FlaskClient) -> None:
    assert client.post('/api/memos', json={'title': 7}).status_code == 400
    assert client.post('/api/memos', json={'source': 'x' * 33}).status_code == 400
    assert client.post('/api/memos', json=['nope']).status_code == 400


# --- upload ---------------------------------------------------------------


def test_upload_stores_bytes_and_queues_transcription(client: FlaskClient) -> None:
    memo = _create(client)
    resp = _upload(client, memo['id'], query_string={'duration_s': '17.01'})
    assert resp.status_code == 200
    row = resp.get_json()
    assert row['has_audio'] is True
    assert row['mime'] == WEBM
    assert row['duration_s'] == 17.01
    assert row['transcript_state'] == 'pending'
    assert 'audio' not in row


def test_upload_is_retryable_and_replaces(client: FlaskClient) -> None:
    memo = _create(client)
    assert _upload(client, memo['id'], b'first').status_code == 200
    assert _upload(client, memo['id'], b'second').status_code == 200
    assert client.get(f'/api/memos/{memo["id"]}/audio').data == b'second'


def test_upload_rejects_unlisted_type(client: FlaskClient) -> None:
    memo = _create(client)
    assert _upload(client, memo['id'], content_type='video/mp4').status_code == 415
    assert _upload(client, memo['id'], content_type='application/json').status_code == 415
    assert client.put(f'/api/memos/{memo["id"]}/audio', data=AUDIO).status_code == 415


def test_upload_rejects_empty_and_oversize(client: FlaskClient, monkeypatch: Any) -> None:
    memo = _create(client)
    assert _upload(client, memo['id'], b'').status_code == 400
    monkeypatch.setattr(memos, 'MAX_AUDIO_BYTES', 100)
    assert _upload(client, memo['id'], b'x' * 101).status_code == 413
    assert _upload(client, memo['id'], b'x' * 100).status_code == 200


def test_upload_rejects_bad_duration(client: FlaskClient) -> None:
    memo = _create(client)
    for bad in ('abc', '-1', 'nan', 'inf'):
        assert _upload(client, memo['id'], query_string={'duration_s': bad}).status_code == 400


def test_upload_to_missing_memo_is_404(client: FlaskClient) -> None:
    assert _upload(client, 999).status_code == 404


# --- playback -------------------------------------------------------------


def test_audio_round_trips_with_its_type(client: FlaskClient) -> None:
    memo = _create(client)
    _upload(client, memo['id'])
    resp = client.get(f'/api/memos/{memo["id"]}/audio')
    assert resp.status_code == 200
    assert resp.data == AUDIO
    assert resp.mimetype == 'audio/webm'
    assert f'memo-{memo["id"]}.webm' in resp.headers['Content-Disposition']


def test_audio_answers_range_requests(client: FlaskClient) -> None:
    memo = _create(client)
    _upload(client, memo['id'])
    resp = client.get(f'/api/memos/{memo["id"]}/audio', headers={'Range': 'bytes=10-19'})
    assert resp.status_code == 206
    assert resp.data == AUDIO[10:20]
    assert resp.headers['Content-Range'] == f'bytes 10-19/{len(AUDIO)}'


def test_audio_404_without_audio_or_memo(client: FlaskClient) -> None:
    memo = _create(client)
    assert client.get(f'/api/memos/{memo["id"]}/audio').status_code == 404
    assert client.get('/api/memos/999/audio').status_code == 404


# --- list / get -----------------------------------------------------------


def _backdate(memo_id: int, timestamp: str) -> None:
    """Move a memo to a chosen instant."""
    conn = db.get_connection()
    conn.execute('UPDATE voice_memos SET timestamp = ? WHERE id = ?', (timestamp, memo_id))
    conn.commit()
    conn.close()


def test_list_is_newest_first_without_blobs(client: FlaskClient) -> None:
    first, second = _create(client), _create(client)
    _upload(client, first['id'])
    body = client.get('/api/memos').get_json()
    assert [m['id'] for m in body['memos']] == [second['id'], first['id']]
    assert (body['count'], body['total']) == (2, 2)
    assert all('audio' not in m for m in body['memos'])
    assert body['memos'][1]['has_audio'] is True


def test_list_filters_by_inclusive_window(client: FlaskClient) -> None:
    ids = [_create(client)['id'] for _ in range(3)]
    for memo_id, hour in zip(ids, (10, 12, 14), strict=True):
        _backdate(memo_id, f'2026-07-01T{hour}:00:00.000Z')
    body = client.get(
        '/api/memos', query_string={'start': '2026-07-01T12:00:00Z', 'end': '2026-07-01T14:00:00Z'}
    ).get_json()
    assert [m['id'] for m in body['memos']] == [ids[2], ids[1]]
    assert body['total'] == 2
    only_start = client.get('/api/memos', query_string={'start': '2026-07-01T13:00:00Z'})
    assert [m['id'] for m in only_start.get_json()['memos']] == [ids[2]]


def test_list_keyset_pages(client: FlaskClient) -> None:
    ids = [_create(client)['id'] for _ in range(5)]
    page = client.get('/api/memos', query_string={'limit': 2}).get_json()
    assert [m['id'] for m in page['memos']] == ids[:2:-1]
    assert (page['count'], page['total']) == (2, 5)
    nxt = client.get('/api/memos', query_string={'limit': 2, 'before_id': ids[3]}).get_json()
    assert [m['id'] for m in nxt['memos']] == [ids[2], ids[1]]
    assert nxt['total'] == 5


def test_list_rejects_bad_params(client: FlaskClient) -> None:
    assert client.get('/api/memos', query_string={'start': 'yesterday'}).status_code == 400
    assert client.get('/api/memos', query_string={'before_id': 'x'}).status_code == 400
    assert client.get('/api/memos', query_string={'limit': 0}).status_code == 400


def test_waveform_is_decoded(client: FlaskClient) -> None:
    memo = _create(client)
    conn = db.get_connection()
    conn.execute("UPDATE voice_memos SET waveform = '[0, 128, 255]' WHERE id = ?", (memo['id'],))
    conn.commit()
    conn.close()
    assert client.get(f'/api/memos/{memo["id"]}').get_json()['waveform'] == [0, 128, 255]


def test_get_missing_memo_is_404(client: FlaskClient) -> None:
    assert client.get('/api/memos/999').status_code == 404


# --- edit / delete --------------------------------------------------------


def test_patch_title_and_notes_leaves_transcript_state(client: FlaskClient) -> None:
    memo = _create(client)
    _upload(client, memo['id'])
    resp = client.patch(f'/api/memos/{memo["id"]}', json={'title': ' Bridge ', 'notes': 'old'})
    row = resp.get_json()
    assert (row['title'], row['notes']) == ('Bridge', 'old')
    assert row['transcript_state'] == 'pending'


def test_patch_transcript_marks_it_manual_and_done(client: FlaskClient) -> None:
    memo = _create(client)
    _upload(client, memo['id'])
    row = client.patch(f'/api/memos/{memo["id"]}', json={'transcript': 'red awning'}).get_json()
    assert row['transcript'] == 'red awning'
    assert (row['transcript_state'], row['transcript_model']) == ('done', 'manual')


def test_patch_rejects_unknown_or_mistyped_fields(client: FlaskClient) -> None:
    memo = _create(client)
    url = f'/api/memos/{memo["id"]}'
    assert client.patch(url, json={'lat': 1.0}).status_code == 400
    assert client.patch(url, json={'title': None}).status_code == 400
    assert client.patch(url, json={}).status_code == 400
    assert client.patch('/api/memos/999', json={'title': 'x'}).status_code == 404


def test_upload_after_a_manual_transcript_requeues(client: FlaskClient) -> None:
    memo = _create(client)
    client.patch(f'/api/memos/{memo["id"]}', json={'transcript': 'typed by hand'})
    assert _upload(client, memo['id']).get_json()['transcript_state'] == 'pending'


def test_delete_removes_the_memo_and_its_audio(client: FlaskClient) -> None:
    memo = _create(client)
    _upload(client, memo['id'])
    assert client.delete(f'/api/memos/{memo["id"]}').status_code == 204
    assert client.get(f'/api/memos/{memo["id"]}').status_code == 404
    assert client.get(f'/api/memos/{memo["id"]}/audio').status_code == 404
    assert client.delete(f'/api/memos/{memo["id"]}').status_code == 404
