"""The runner's download layer + staging-dir management.

Downloads stream into the staging directory (``updater.paths.staging_dir``)
as ``<name>.part`` and atomically rename on success, so a killed or failed
download can never be mistaken for a staged file. Progress prints as plain
lines (the runner's output is a log file, not a TTY — no carriage-return
tricks).

Staged transfer files (the OSM/wiki transfer DBs built off-Pi, a phone
Takeout export) are detected by their conventional filenames in the same
directory — the producing tools' default output names, documented per chunk
in :data:`STAGED_NAMES`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests

from common.datagov import find_api_key
from updater.paths import staging_dir

#: Upstream sources for the Phase 2 direct-download chunks.
RIDB_URL = 'https://ridb.recreation.gov/downloads/RIDBFullExport_V1_CSV.zip'
GNIS_URL = (
    'https://prd-tnm.s3.amazonaws.com/StagedProducts/GeographicNames/'
    'DomesticNames/DomesticNames_National_Text.zip'
)
#: GeoNames per-country dumps (every feature, population where the census has
#: one) — the worldwide ``cities500`` has a 500-resident floor that drops the
#: small towns the Drive compass most wants. North America = the basemap.
GEONAMES_DUMPS: tuple[str, ...] = ('US', 'CA', 'MX')
GEONAMES_DUMP_URL = 'https://download.geonames.org/export/dump/{cc}.zip'
GEONAMES_ADMIN1_URL = 'https://download.geonames.org/export/dump/admin1CodesASCII.txt'

#: Town-stats sources (tools/import_town_stats.py). The ACS 5-year tables are
#: published per vintage (end year) each winter; the newest one that exists
#: is probed for rather than pinned, from last year back to the floor.
ACS_TABLE_URL = (
    'https://www2.census.gov/programs-surveys/acs/summary_file/{year}/'
    'table-based-SF/data/5YRData/acsdt5y{year}-{table}.dat'
)
ACS_TABLES: dict[str, str] = {'acs_income': 'b19013', 'acs_home_value': 'b25077'}
ACS_MIN_YEAR = 2023
GAZETTEER_URL = (
    'https://www2.census.gov/geo/docs/maps-data/data/gazetteer/'
    '2024_Gazetteer/2024_Gaz_{kind}_national.zip'
)
CBSA_URL = (
    'https://www2.census.gov/programs-surveys/metro-micro/geographies/'
    'reference-files/2023/delineation-files/list1_2023.xlsx'
)
ZILLOW_ZHVI_URL = (
    'https://files.zillowstatic.com/research/public_csvs/zhvi/'
    '{level}_zhvi_uc_sfrcondo_tier_0.33_0.67_sm_sa_month.csv'
)
ZILLOW_LEVELS: tuple[str, ...] = ('City', 'County', 'Metro', 'State')

#: Keyed town-stats sources (the api.data.gov key — ``common.datagov``): the
#: GSA's CONUS lodging per-diem table (one call, every rate area) and the
#: College Scorecard's operating institutions (paged).
PERDIEM_URL = 'https://api.gsa.gov/travel/perdiem/v2/rates/conus/lodging/{year}'
SCORECARD_URL = 'https://api.data.gov/ed/collegescorecard/v1/schools'
SCORECARD_FIELDS: tuple[str, ...] = (
    'id',
    'school.name',
    'school.city',
    'school.state',
    'school.online_only',
    'location.lat',
    'location.lon',
    'latest.student.size',
    'latest.student.grad_students',
)
SCORECARD_PAGE = 100
#: Page cap — a paging bug must not walk the API forever (~62 pages today).
SCORECARD_MAX_PAGES = 200

#: Conventional staged filename per staged-import chunk: the producing tool's
#: default output name (``tools/build_osm_pois.py`` / ``tools/fetch_wikipedia.py``)
#: or the Takeout export's own name. Detection is by exact name in the staging dir.
STAGED_NAMES: dict[str, str] = {
    'osm': 'osm-places.db',
    'wiki': 'wiki-cache.db',
    'phone': 'Timeline.json',
}

_CHUNK_BYTES = 1 << 20
_PROGRESS_EVERY_BYTES = 25 * (1 << 20)


def staged_file(chunk_id: str) -> Path | None:
    """The staged transfer file waiting for ``chunk_id``, or None.

    Args:
        chunk_id: A key of :data:`STAGED_NAMES`; other ids never have staged
            files and always return None.

    Returns:
        The file's path when present in the staging dir, else None.
    """
    name = STAGED_NAMES.get(chunk_id)
    if name is None:
        return None
    path = staging_dir() / name
    return path if path.is_file() else None


def staged_detail(chunk_id: str) -> dict[str, Any] | None:
    """Status-payload facts about a chunk's staged file (path, size, mtime).

    Args:
        chunk_id: The chunk to look up.

    Returns:
        ``{'path', 'size_bytes', 'mtime_unix'}`` when a staged file exists,
        else None (also for chunks that never stage).
    """
    path = staged_file(chunk_id)
    if path is None:
        return None
    st = path.stat()
    return {'path': str(path), 'size_bytes': st.st_size, 'mtime_unix': st.st_mtime}


def _progress_line(done: int, total: int | None) -> str:
    """One log line of download progress, with or without a known total."""
    mb = done / 1e6
    if not total:
        return f'  {mb:,.1f} MB'
    return f'  {mb:,.1f} / {total / 1e6:,.1f} MB ({done * 100 // total}%)'


def download(url: str, dest: Path, timeout: float = 60.0) -> Path:
    """Stream ``url`` to ``dest`` via a ``.part`` file + atomic rename.

    Prints a progress line every ~25 MB so the run log shows a stalled
    download as a stopped counter rather than silence.

    Args:
        url: The source URL.
        dest: Final path (its parent is created; an existing file is replaced
            only after the new download completes).
        timeout: Per-read socket timeout in seconds.

    Returns:
        ``dest``.

    Raises:
        requests.HTTPError: On a non-2xx response.
        OSError: On filesystem errors.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + '.part')
    print(f'Downloading {url}', flush=True)
    with requests.get(url, stream=True, timeout=timeout) as resp:
        resp.raise_for_status()
        header = resp.headers.get('Content-Length')
        total = int(header) if header and header.isdigit() else None
        done = 0
        next_report = _PROGRESS_EVERY_BYTES
        with part.open('wb') as out:
            for block in resp.iter_content(chunk_size=_CHUNK_BYTES):
                out.write(block)
                done += len(block)
                if done >= next_report:
                    print(_progress_line(done, total), flush=True)
                    next_report += _PROGRESS_EVERY_BYTES
    part.replace(dest)
    print(f'Saved {dest} ({done / 1e6:,.1f} MB)', flush=True)
    return dest


def download_ridb() -> Path:
    """Fetch the RIDB full CSV export (~245 MB) into staging."""
    return download(RIDB_URL, staging_dir() / 'RIDBFullExport_V1_CSV.zip')


def download_gnis() -> Path:
    """Fetch the USGS GNIS Domestic Names national zip (~37 MB) into staging."""
    return download(GNIS_URL, staging_dir() / 'DomesticNames_National_Text.zip')


def download_geonames() -> tuple[list[Path], Path]:
    """Fetch the GeoNames country dumps (US ~71 MB, CA ~8, MX ~15) + ``admin1CodesASCII.txt``.

    Returns:
        ``(dump_zips, admin1_codes)`` — the importer takes all of them.
    """
    zips = [
        download(GEONAMES_DUMP_URL.format(cc=cc), staging_dir() / f'{cc}.zip')
        for cc in GEONAMES_DUMPS
    ]
    admin1 = download(GEONAMES_ADMIN1_URL, staging_dir() / 'admin1CodesASCII.txt')
    return zips, admin1


def _is_acs_table(url: str, timeout: float) -> bool:
    """Whether ``url`` serves a real ACS table file.

    The Census site answers a missing file with a 200 HTML "Request
    Rejected" page, so the status code proves nothing — the first bytes
    must be the table's ``GEO_ID|`` header.

    Args:
        url: A table-based summary file URL.
        timeout: Request timeout in seconds.

    Returns:
        True when the body starts like a table file.
    """
    with requests.get(url, headers={'Range': 'bytes=0-63'}, stream=True, timeout=timeout) as resp:
        if resp.status_code not in (200, 206):
            return False
        head = next(resp.iter_content(chunk_size=64), b'')
    return bytes(head).startswith(b'GEO_ID|')


def latest_acs_year(this_year: int | None = None, timeout: float = 30.0) -> int:
    """Find the newest published ACS 5-year vintage.

    Probes the first table's URL from last year down to :data:`ACS_MIN_YEAR`.

    Args:
        this_year: The current year (defaults to today's, UTC).
        timeout: Per-request timeout in seconds.

    Returns:
        The vintage's end year.

    Raises:
        RuntimeError: When no vintage in the range serves a table.
    """
    year = this_year if this_year is not None else datetime.now(UTC).year
    table = next(iter(ACS_TABLES.values()))
    for candidate in range(year - 1, ACS_MIN_YEAR - 1, -1):
        if _is_acs_table(ACS_TABLE_URL.format(year=candidate, table=table), timeout):
            return candidate
    raise RuntimeError(f'No ACS 5-year vintage found from {year - 1} back to {ACS_MIN_YEAR}')


def perdiem_fiscal_year(today: datetime | None = None) -> int:
    """The federal fiscal year in force: it starts in October and is named for the next year.

    Args:
        today: Clock override for tests.

    Returns:
        The fiscal year (December 2026 → 2027).
    """
    now = today or datetime.now(UTC)
    return now.year + 1 if now.month >= 10 else now.year


def _keyed_json(url: str, key: str, params: Mapping[str, str] | None = None) -> Any:
    """GET one JSON document from an api.data.gov API, the key in a header.

    Args:
        url: The endpoint.
        key: The api.data.gov key.
        params: Query parameters.

    Returns:
        The decoded body.

    Raises:
        requests.HTTPError: On a non-2xx response.
    """
    resp = requests.get(url, params=params, headers={'X-Api-Key': key}, timeout=60.0)
    resp.raise_for_status()
    return resp.json()


def _write_json(dest: Path, document: Any) -> Path:
    """Write a JSON document via a ``.part`` file + atomic rename."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + '.part')
    part.write_text(json.dumps(document))
    part.replace(dest)
    return dest


def download_perdiem(key: str, dest: Path) -> Path:
    """Fetch the GSA lodging per-diem table for the fiscal year in force.

    Falls back one year when the new year's table is not published yet.

    Args:
        key: The api.data.gov key.
        dest: Where to write ``{'fiscal_year', 'rates'}``.

    Returns:
        ``dest``.

    Raises:
        RuntimeError: When neither year returns any rates.
    """
    newest = perdiem_fiscal_year()
    for year in (newest, newest - 1):
        print(f'Fetching GSA per diem FY{year}', flush=True)
        rates = _keyed_json(PERDIEM_URL.format(year=year), key)
        if isinstance(rates, list) and rates:
            print(f'  {len(rates):,} rate areas', flush=True)
            return _write_json(dest, {'fiscal_year': year, 'rates': rates})
    raise RuntimeError(f'GSA per diem: no rates for FY{newest} or FY{newest - 1}')


def download_colleges(key: str, dest: Path) -> Path:
    """Fetch every operating institution from the College Scorecard (paged).

    Args:
        key: The api.data.gov key.
        dest: Where to write ``{'schools'}``.

    Returns:
        ``dest``.
    """
    print('Fetching College Scorecard institutions', flush=True)
    schools: list[dict[str, Any]] = []
    for page in range(SCORECARD_MAX_PAGES):
        body = _keyed_json(
            SCORECARD_URL,
            key,
            {
                'school.operating': '1',
                'fields': ','.join(SCORECARD_FIELDS),
                'per_page': str(SCORECARD_PAGE),
                'page': str(page),
            },
        )
        results = body.get('results') or []
        schools.extend(results)
        if len(results) < SCORECARD_PAGE:
            break
    print(f'  {len(schools):,} institutions', flush=True)
    return _write_json(dest, {'schools': schools})


def download_townstats() -> dict[str, Path]:
    """Fetch the town-stats sources (~150 MB: ACS tables, Census name files, Zillow ZHVI).

    With an api.data.gov key on the machine (``common.datagov``) it also
    fetches the GSA per-diem table and the College Scorecard list; without
    one those two are skipped and the importer leaves their rows alone.

    Returns:
        ``tools/import_town_stats.py`` argument name → staged file.
    """
    stage = staging_dir() / 'townstats'
    year = latest_acs_year()
    files: dict[str, Path] = {}
    for arg, table in ACS_TABLES.items():
        url = ACS_TABLE_URL.format(year=year, table=table)
        files[arg] = download(url, stage / url.rsplit('/', 1)[1])
    for arg, kind in (
        ('gaz_places', 'place'),
        ('gaz_cousubs', 'cousubs'),
        ('gaz_counties', 'counties'),
    ):
        url = GAZETTEER_URL.format(kind=kind)
        files[arg] = download(url, stage / url.rsplit('/', 1)[1])
    files['cbsa'] = download(CBSA_URL, stage / CBSA_URL.rsplit('/', 1)[1])
    for level in ZILLOW_LEVELS:
        files[f'zillow_{level.lower()}'] = download(
            ZILLOW_ZHVI_URL.format(level=level), stage / f'zhvi_{level.lower()}.csv'
        )
    key = find_api_key()
    if key is None:
        print('No api.data.gov key on this machine — skipping per diem + colleges', flush=True)
    else:
        files['perdiem'] = download_perdiem(key, stage / 'perdiem.json')
        files['colleges'] = download_colleges(key, stage / 'colleges.json')
    return files
