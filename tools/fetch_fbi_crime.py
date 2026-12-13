"""Pull agency-level crime counts from the FBI Crime Data Explorer API.

Builds the compact transfer file (``fbi-crime.json``) the town-stats importer
turns into ``violent_crime`` / ``property_crime`` region stats. The FBI
publishes per *law-enforcement agency*, not per area, so this tool only
collects: one row per city or county agency with its pooled offense counts,
the population it serves, and where it is — mapping agencies onto regions is
the importer's job.

The API (``https://api.usa.gov/crime/fbi/cde/``, an api.data.gov key) has no
bulk endpoint: one call lists a state's agencies, then one call per agency
per offense returns its monthly counts — about 36k small calls for the
country. Progress is appended to ``progress.jsonl`` in the cache directory as
each call lands, so an interrupted or rate-limited run resumes where it
stopped; a finished run only recompiles the output.

The key resolves from ``--api-key``, ``$DATA_GOV_API_KEY``, or a
``DATA_GOV_API_KEY=...`` line in ``/etc/default/gps-datagov`` (the Pi's
secret file), and is sent as a header so it never lands in a URL or a log.

Usage::

    uv run tools/fetch_fbi_crime.py --out fbi-crime.json [--states WY CO] [--end-year 2025]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests

from common.cli import INTERRUPTED_EXIT, run_cli

API_ROOT = 'https://api.usa.gov/crime/fbi/cde'
DEFAULT_ENV_FILE = Path('/etc/default/gps-datagov')
KEY_NAME = 'DATA_GOV_API_KEY'
DEFAULT_CACHE_DIR = Path.home() / '.cache' / 'gps-dashboard' / 'fbi-cde'

#: The two summary offenses pulled per agency (the API's slugs).
OFFENSES: tuple[str, ...] = ('violent-crime', 'property-crime')
#: Agency types that map onto a region: a city department onto its place, a
#: county sheriff onto its county. State police, campus, tribal and federal
#: agencies overlap those and are left out.
AGENCY_TYPES: frozenset[str] = frozenset({'City', 'County'})
#: Calendar years pooled per agency — a single year of a small town's counts
#: is mostly noise.
POOL_YEARS = 3
STATES: tuple[str, ...] = (
    'AL', 'AK', 'AZ', 'AR', 'CA', 'CO', 'CT', 'DE', 'DC', 'FL', 'GA', 'HI', 'ID', 'IL', 'IN',
    'IA', 'KS', 'KY', 'LA', 'ME', 'MD', 'MA', 'MI', 'MN', 'MS', 'MO', 'MT', 'NE', 'NV', 'NH',
    'NJ', 'NM', 'NY', 'NC', 'ND', 'OH', 'OK', 'OR', 'PA', 'RI', 'SC', 'SD', 'TN', 'TX', 'UT',
    'VT', 'VA', 'WA', 'WV', 'WI', 'WY',
)  # fmt: skip

#: The API's burst bucket is ~10 calls a second; stay well under it.
MIN_INTERVAL_S = 0.2
#: Calls take ~2 s each, so the pacer (not the pool) is the limit only with
#: enough threads in flight.
WORKERS = 10
RETRIES = 6
#: Wait after a 429/5xx when the response names no ``Retry-After``, seconds.
BACKOFF_S = 30.0
TIMEOUT_S = 60.0
US_NAME = 'United States'


class _Pacer:
    """Spaces calls across threads to one per :data:`MIN_INTERVAL_S`."""

    def __init__(self, interval: float) -> None:
        self._interval = interval
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        """Block until this thread's turn."""
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next)
            self._next = slot + self._interval
        if slot > now:
            time.sleep(slot - now)


def resolve_api_key(cli_key: str | None, env_file: Path = DEFAULT_ENV_FILE) -> str:
    """Resolve the api.data.gov key: ``--api-key`` → ``$DATA_GOV_API_KEY`` → the env file.

    Args:
        cli_key: The ``--api-key`` value, if given.
        env_file: The secret file to fall back to (a ``DATA_GOV_API_KEY=...`` line).

    Returns:
        The key.

    Raises:
        SystemExit: When no key can be found anywhere.
    """
    if cli_key:
        return cli_key
    env_key = os.environ.get(KEY_NAME)
    if env_key:
        return env_key.strip()
    try:
        lines = env_file.read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        name, _, value = line.strip().partition('=')
        if name == KEY_NAME and value:
            return value.strip('\'"')
    raise SystemExit(
        f'No api.data.gov key: pass --api-key, set {KEY_NAME}, or add {KEY_NAME}=... to {env_file}'
    )


def pool_years(end_year: int | None = None, today: datetime | None = None) -> list[int]:
    """The calendar years to pool: :data:`POOL_YEARS` ending at ``end_year``.

    Args:
        end_year: The last year to include; defaults to last calendar year
            (the newest one that can be complete).
        today: Clock override for tests.

    Returns:
        The years, ascending.
    """
    last = end_year if end_year is not None else (today or datetime.now(UTC)).year - 1
    return list(range(last - POOL_YEARS + 1, last + 1))


def parse_agencies(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Flatten a state's agency listing to the city and county agencies.

    Args:
        payload: The ``agency/byStateAbbr`` response — county name → agencies.

    Returns:
        One record per :data:`AGENCY_TYPES` agency: ``ori``, ``name``,
        ``type``, ``state``, ``counties``, ``lat``, ``lon``. An agency listed
        under several counties appears once.
    """
    seen: dict[str, dict[str, Any]] = {}
    for agencies in payload.values():
        if not isinstance(agencies, list):
            continue
        for agency in agencies:
            ori = agency.get('ori')
            if not ori or agency.get('agency_type_name') not in AGENCY_TYPES:
                continue
            seen.setdefault(
                ori,
                {
                    'ori': ori,
                    'name': agency.get('agency_name') or '',
                    'type': agency['agency_type_name'],
                    'state': agency.get('state_abbr') or '',
                    'counties': agency.get('counties') or '',
                    'lat': agency.get('latitude'),
                    'lon': agency.get('longitude'),
                },
            )
    return list(seen.values())


def _by_year(series: Mapping[str, Any] | None, years: Sequence[int]) -> dict[int, list[float]]:
    """Group a ``MM-YYYY`` → value series' non-null values by calendar year."""
    grouped: dict[int, list[float]] = {year: [] for year in years}
    for month, value in (series or {}).items():
        year = int(month[-4:]) if month[-4:].isdigit() else 0
        if year in grouped and isinstance(value, int | float):
            grouped[year].append(float(value))
    return grouped


def reduce_offense(
    payload: Mapping[str, Any], agency_name: str, years: Sequence[int]
) -> dict[str, Any]:
    """Boil one ``summarized/agency`` response down to pooled totals.

    A year counts only when the agency reported all twelve months and has a
    population for it; the offense count and the population are then summed
    over the counted years, so ``count / person_years`` is a pooled annual
    rate. The national rate rides in every response and is reduced the same
    way.

    Args:
        payload: The API response.
        agency_name: The agency's listed name — its key in the response.
        years: The calendar years to pool.

    Returns:
        ``{'count', 'person_years', 'years', 'us_rate'}`` — ``us_rate`` is
        the mean annual national rate per 100k over ``years`` (None when the
        response lacks it).
    """
    offenses = payload.get('offenses') or {}
    actuals = _by_year((offenses.get('actuals') or {}).get(f'{agency_name} Offenses'), years)
    population = _by_year(
        ((payload.get('populations') or {}).get('population') or {}).get(agency_name), years
    )
    count = 0.0
    person_years = 0.0
    counted: list[int] = []
    for year in years:
        if len(actuals[year]) == 12 and population[year] and population[year][0] > 0:
            count += sum(actuals[year])
            person_years += population[year][0]
            counted.append(year)
    us = _by_year((offenses.get('rates') or {}).get(f'{US_NAME} Offenses'), years)
    us_years = [sum(us[year]) for year in years if len(us[year]) == 12]
    return {
        'count': count,
        'person_years': person_years,
        'years': counted,
        'us_rate': sum(us_years) / len(us_years) if us_years else None,
    }


def compile_output(
    agencies: Iterable[Mapping[str, Any]],
    done: Mapping[tuple[str, str], Mapping[str, Any]],
    years: Sequence[int],
) -> dict[str, Any]:
    """Assemble the transfer document from the agency list and the reduced calls.

    Args:
        agencies: :func:`parse_agencies` records.
        done: ``(ori, offense)`` → :func:`reduce_offense` result.
        years: The pooled years.

    Returns:
        ``{'period', 'generated_at', 'us', 'agencies'}`` — ``us`` is offense →
        national annual rate per 100k; each agency carries offense →
        ``{'count', 'person_years', 'years'}`` for the offenses it has a
        complete year of. Agencies with nothing usable are left out.
    """
    us: dict[str, float] = {}
    rows: list[dict[str, Any]] = []
    for agency in agencies:
        offenses: dict[str, dict[str, float]] = {}
        for offense in OFFENSES:
            reduced = done.get((agency['ori'], offense))
            if reduced is None:
                continue
            if reduced.get('us_rate') is not None:
                us.setdefault(offense, reduced['us_rate'])
            if reduced['person_years'] > 0:
                offenses[offense] = {
                    'count': reduced['count'],
                    'person_years': reduced['person_years'],
                    'years': len(reduced['years']),
                }
        if offenses:
            rows.append({**agency, 'offenses': offenses})
    return {
        'period': f'{years[0]}-{years[-1]}',
        'generated_at': datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%S.000Z'),
        'us': us,
        'agencies': rows,
    }


class Client:
    """A paced, retrying session against the Crime Data Explorer API."""

    def __init__(self, api_key: str) -> None:
        self._session = requests.Session()
        self._session.headers['X-Api-Key'] = api_key
        self._pacer = _Pacer(MIN_INTERVAL_S)

    def get(self, path: str, params: Mapping[str, str] | None = None) -> dict[str, Any]:
        """GET one JSON document, waiting out rate limits and server errors.

        Args:
            path: Path under :data:`API_ROOT`.
            params: Query parameters.

        Returns:
            The decoded JSON object.

        Raises:
            requests.HTTPError: On a 4xx other than 429, or when retries run out.
        """
        for attempt in range(RETRIES):
            self._pacer.wait()
            try:
                resp = self._session.get(f'{API_ROOT}/{path}', params=params, timeout=TIMEOUT_S)
            except (requests.ConnectionError, requests.Timeout):
                if attempt == RETRIES - 1:
                    raise
                time.sleep(BACKOFF_S)
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt == RETRIES - 1:
                    resp.raise_for_status()
                retry_after = resp.headers.get('Retry-After', '')
                time.sleep(float(retry_after) if retry_after.isdigit() else BACKOFF_S)
                continue
            resp.raise_for_status()
            body: dict[str, Any] = resp.json()
            return body
        raise requests.HTTPError(f'{path}: retries exhausted')


def load_progress(path: Path, years: Sequence[int]) -> dict[tuple[str, str], dict[str, Any]]:
    """Read the reduced calls already on disk for this year span.

    Args:
        path: The ``progress.jsonl`` file (missing = nothing done).
        years: The pooled years; lines from another span are ignored.

    Returns:
        ``(ori, offense)`` → reduced result.
    """
    done: dict[tuple[str, str], dict[str, Any]] = {}
    span = f'{years[0]}-{years[-1]}'
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return done
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue  # a torn last line from a killed run
        if record.get('span') == span:
            done[(record['ori'], record['offense'])] = record['reduced']
    return done


def fetch_agencies(client: Client, states: Sequence[str], cache: Path) -> list[dict[str, Any]]:
    """List the city and county agencies of ``states``, caching each state's listing.

    Args:
        client: The API client.
        states: USPS codes.
        cache: The cache directory.

    Returns:
        :func:`parse_agencies` records across the states.
    """
    agencies: list[dict[str, Any]] = []
    for state in states:
        path = cache / 'agencies' / f'{state}.json'
        if path.exists():
            payload = json.loads(path.read_text())
        else:
            payload = client.get(f'agency/byStateAbbr/{state}')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload))
        agencies.extend(parse_agencies(payload))
    return agencies


def fetch_offenses(
    client: Client,
    agencies: Sequence[Mapping[str, Any]],
    years: Sequence[int],
    progress_path: Path,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Pull every missing agency × offense call, appending each to the progress file.

    Ctrl+C cancels the queued calls, reports what landed and exits 130 —
    everything already appended is kept for the next run.

    Args:
        client: The API client.
        agencies: The agencies to cover.
        years: The pooled years.
        progress_path: The append-only ``progress.jsonl``.

    Returns:
        ``(ori, offense)`` → reduced result, old and new.
    """
    done = load_progress(progress_path, years)
    todo = [
        (agency, offense)
        for agency in agencies
        for offense in OFFENSES
        if (agency['ori'], offense) not in done
    ]
    print(f'{len(done):,} calls already on disk, {len(todo):,} to make', flush=True)
    if not todo:
        return done
    span = f'{years[0]}-{years[-1]}'
    window = {'from': f'01-{years[0]}', 'to': f'12-{years[-1]}'}

    def pull(agency: Mapping[str, Any], offense: str) -> dict[str, Any]:
        """One agency × offense call, reduced."""
        payload = client.get(f'summarized/agency/{agency["ori"]}/{offense}', window)
        return reduce_offense(payload, agency['name'], years)

    failed = 0
    started = time.monotonic()
    progress_path.parent.mkdir(parents=True, exist_ok=True)
    with (
        progress_path.open('a', buffering=1) as log,
        ThreadPoolExecutor(max_workers=WORKERS) as pool,
    ):
        futures: dict[Future[dict[str, Any]], tuple[str, str]] = {
            pool.submit(pull, agency, offense): (agency['ori'], offense) for agency, offense in todo
        }
        try:
            for n, future in enumerate(as_completed(futures), start=1):
                ori, offense = futures[future]
                try:
                    reduced = future.result()
                except requests.RequestException as exc:
                    failed += 1
                    print(f'  {ori} {offense}: {exc}', flush=True)
                    continue
                done[(ori, offense)] = reduced
                record = {'span': span, 'ori': ori, 'offense': offense, 'reduced': reduced}
                log.write(json.dumps(record) + '\n')
                if n % 500 == 0:
                    rate = n / (time.monotonic() - started)
                    left = (len(todo) - n) / rate / 60
                    print(
                        f'  {n:,} / {len(todo):,} ({rate:.1f}/s, ~{left:.0f} min left)', flush=True
                    )
        except KeyboardInterrupt:
            for pending in futures:
                pending.cancel()
            print(
                f'\nInterrupted. {len(done):,} calls on disk ({failed} failed); re-run to resume.',
                file=sys.stderr,
            )
            pool.shutdown(wait=False, cancel_futures=True)
            sys.exit(INTERRUPTED_EXIT)
    if failed:
        print(f'{failed} calls failed — re-run to retry them', flush=True)
    return done


def run(args: argparse.Namespace) -> int:
    """List agencies, pull the missing calls, and write the transfer file.

    Args:
        args: Parsed arguments.

    Returns:
        A process exit code (1 when some calls failed, so a chunk run reads
        as incomplete rather than silently thin).
    """
    client = Client(resolve_api_key(args.api_key))
    cache = Path(args.cache_dir)
    years = pool_years(args.end_year)
    states = [s.upper() for s in args.states] if args.states else list(STATES)
    print(f'Pooling {years[0]}-{years[-1]} for {len(states)} states', flush=True)
    agencies = fetch_agencies(client, states, cache)
    print(f'{len(agencies):,} city + county agencies', flush=True)
    done = fetch_offenses(client, agencies, years, cache / 'progress.jsonl')
    output = compile_output(agencies, done, years)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    part = out.with_name(out.name + '.part')
    part.write_text(json.dumps(output))
    part.replace(out)
    missing = sum((a['ori'], o) not in done for a in agencies for o in OFFENSES)
    print(
        f'Wrote {out}: {len(output["agencies"]):,} agencies with usable data, '
        f'national rates { ({k: round(v, 1) for k, v in output["us"].items()}) }',
        flush=True,
    )
    return 1 if missing else 0


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: Argument list (defaults to ``sys.argv``).

    Returns:
        The parsed namespace.
    """
    parser = argparse.ArgumentParser(description=(__doc__ or '').split('\n', 1)[0])
    parser.add_argument('--out', required=True, help='Transfer file to write (fbi-crime.json)')
    parser.add_argument('--states', nargs='*', help='USPS codes to pull (default: all)')
    parser.add_argument('--end-year', type=int, help='Last pooled year (default: last year)')
    parser.add_argument('--cache-dir', default=str(DEFAULT_CACHE_DIR), help='Resume cache')
    parser.add_argument('--api-key', help=f'api.data.gov key (else ${KEY_NAME} or the env file)')
    return parser.parse_args(argv)


def main() -> int:
    """Entry point: parse args and run the pull."""
    return run(parse_args())


if __name__ == '__main__':
    run_cli(main)
