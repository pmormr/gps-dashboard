"""Tests for the runner's download layer (``updater.fetch``): atomic staging
downloads against a faked ``requests`` session, and staged-file detection.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import TracebackType
from typing import Any

import pytest
import requests

from updater import fetch


@pytest.fixture
def staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A hermetic staging dir via the env override."""
    path = tmp_path / 'staging'
    monkeypatch.setenv('GPS_STAGING_DIR', str(path))
    return path


class _FakeResponse:
    """The slice of a streaming ``requests`` response the downloader touches."""

    def __init__(self, blocks: list[bytes], status: int = 200, length: str | None = None) -> None:
        self._blocks = blocks
        self.status_code = status
        self.headers = {'Content-Length': length} if length is not None else {}

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f'{self.status_code}')

    def iter_content(self, chunk_size: int) -> Any:
        yield from self._blocks


def test_download_atomic_rename(
    staging: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    resp = _FakeResponse([b'abc', b'def'], length='6')
    monkeypatch.setattr(requests, 'get', lambda *a, **kw: resp)
    dest = staging / 'export.zip'
    assert fetch.download('https://example.test/x.zip', dest) == dest
    assert dest.read_bytes() == b'abcdef'
    assert not dest.with_name('export.zip.part').exists()
    out = capsys.readouterr().out
    assert 'Saved' in out


def test_download_failure_leaves_no_final_file(
    staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resp = _FakeResponse([], status=503)
    monkeypatch.setattr(requests, 'get', lambda *a, **kw: resp)
    dest = staging / 'export.zip'
    with pytest.raises(requests.HTTPError):
        fetch.download('https://example.test/x.zip', dest)
    assert not dest.exists()


def test_download_mid_stream_error_keeps_existing_file(
    staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = staging / 'export.zip'
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b'old good copy')

    class _Broken(_FakeResponse):
        def iter_content(self, chunk_size: int) -> Any:
            yield b'partial'
            raise requests.ConnectionError('reset')

    monkeypatch.setattr(requests, 'get', lambda *a, **kw: _Broken([]))
    with pytest.raises(requests.ConnectionError):
        fetch.download('https://example.test/x.zip', dest)
    assert dest.read_bytes() == b'old good copy'


def test_staged_detection(staging: Path) -> None:
    assert fetch.staged_file('osm') is None
    assert fetch.staged_detail('osm') is None
    assert fetch.staged_file('satcat') is None, 'non-staging chunks never stage'

    staging.mkdir(parents=True)
    (staging / 'wiki-cache.db').write_bytes(b'x' * 10)
    path = fetch.staged_file('wiki')
    assert path is not None and path.name == 'wiki-cache.db'
    detail = fetch.staged_detail('wiki')
    assert detail is not None
    assert detail['size_bytes'] == 10
    assert set(detail) == {'path', 'size_bytes', 'mtime_unix'}


# --- town-stats sources -----------------------------------------------------------------


def _acs_site(published: str) -> Any:
    """A fake ``requests.get`` for the Census site: one vintage exists.

    Every other URL gets what the real site sends for a missing file — a
    200 HTML "Request Rejected" page.
    """
    asked: list[str] = []

    def get(url: str, **kwargs: Any) -> _FakeResponse:
        asked.append(url)
        body = b'GEO_ID|B19013_E001|B19013_M001\n' if published in url else b'<html><head>'
        return _FakeResponse([body], length=None)

    get.asked = asked  # type: ignore[attr-defined]
    return get


def test_latest_acs_year_takes_the_newest_published(monkeypatch: pytest.MonkeyPatch) -> None:
    site = _acs_site('/2024/')
    monkeypatch.setattr(requests, 'get', site)
    assert fetch.latest_acs_year(this_year=2026) == 2024
    assert ['/2025/' in site.asked[0], '/2024/' in site.asked[1], len(site.asked)] == [
        True,
        True,
        2,
    ]


def test_latest_acs_year_ignores_the_soft_200_error_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(requests, 'get', _acs_site('/none/'))
    with pytest.raises(RuntimeError):
        fetch.latest_acs_year(this_year=2026)


def test_download_townstats_returns_every_importer_argument(
    staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools import import_town_stats

    urls: list[str] = []

    def fake_download(url: str, dest: Path, timeout: float = 60.0) -> Path:
        urls.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b'x')
        return dest

    monkeypatch.setattr(fetch, 'latest_acs_year', lambda: 2024)
    monkeypatch.setattr(fetch, 'download', fake_download)
    monkeypatch.setattr(fetch, 'find_api_key', lambda: None)
    files = fetch.download_townstats()
    assert all(path.parent == staging / 'townstats' for path in files.values())
    assert len({path.name for path in files.values()}) == len(files) == 10
    assert any(url.endswith('acsdt5y2024-b19013.dat') for url in urls)
    # The returned names are exactly the importer's required file arguments.
    argv = [
        part for name, path in files.items() for part in (f'--{name.replace("_", "-")}', str(path))
    ]
    args = import_town_stats.parse_args(argv)
    assert Path(args.zillow_metro) == files['zillow_metro']


def test_download_townstats_adds_the_keyed_sources_when_a_key_exists(
    staging: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools import import_town_stats

    def fake_download(url: str, dest: Path, timeout: float = 60.0) -> Path:
        return dest

    def fake_keyed(url: str, key: str, params: Any = None) -> Any:
        assert key == 'k'
        if 'perdiem' in url:
            return [] if url.endswith('/2027') else [{'City': 'Standard Rate'}]
        page = int(params['page'])
        return {'results': [{'id': page}] * (fetch.SCORECARD_PAGE if page == 0 else 3)}

    monkeypatch.setattr(fetch, 'latest_acs_year', lambda: 2024)
    monkeypatch.setattr(fetch, 'download', fake_download)
    monkeypatch.setattr(fetch, 'find_api_key', lambda: 'k')
    monkeypatch.setattr(fetch, '_keyed_json', fake_keyed)
    monkeypatch.setattr(fetch, 'perdiem_fiscal_year', lambda: 2027)
    files = fetch.download_townstats()
    assert len(files) == 12
    perdiem = json.loads(files['perdiem'].read_text())
    # FY2027 is not published in this fake: the table falls back a year.
    assert perdiem == {'fiscal_year': 2026, 'rates': [{'City': 'Standard Rate'}]}
    assert len(json.loads(files['colleges'].read_text())['schools']) == fetch.SCORECARD_PAGE + 3
    argv = [p for n, path in files.items() for p in (f'--{n.replace("_", "-")}', str(path))]
    assert import_town_stats.parse_args(argv).perdiem == str(files['perdiem'])


def test_perdiem_fiscal_year_turns_over_in_october() -> None:
    from datetime import UTC, datetime

    assert fetch.perdiem_fiscal_year(datetime(2026, 9, 30, tzinfo=UTC)) == 2026
    assert fetch.perdiem_fiscal_year(datetime(2026, 10, 1, tzinfo=UTC)) == 2027
    assert fetch.perdiem_fiscal_year(datetime(2026, 12, 13, tzinfo=UTC)) == 2027
