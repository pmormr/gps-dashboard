"""Pull agency-level crime counts from the FBI Crime Data Explorer API.

Builds the compact transfer file (``fbi-crime.json``) the crime importer
turns into ``violent_crime`` / ``property_crime`` region stats and their
yearly history. The FBI publishes per *law-enforcement agency*, not per
area, so this tool only collects: one row per city or county agency with its
offense count and served population for every complete year since
:data:`START_YEAR`, and where it is — mapping agencies onto regions is the
importer's job. "Complete" is judged here, because the API reports a month
nobody filed as a zero: the cache keeps the monthly counts and
:func:`agency_totals` leaves the years that read as missing reports out of the
transfer file.

The API (``https://api.usa.gov/crime/fbi/cde/``, an api.data.gov key) has no
bulk endpoint: one call lists a state's agencies, then one call per agency
per offense returns its monthly counts for a date range — about 30k calls for
the country, whatever the range. Each landed call is appended to
``calls.jsonl`` in the cache directory with the years it covered, so:

* an interrupted or rate-limited run resumes where it stopped;
* a later run asks each agency only for the years it has not fetched (plus
  the newest fetched year again — late reports revise it), which keeps a
  yearly refresh to small responses;
* a run with nothing new to ask only recompiles the output.

The key resolves from ``--api-key``, ``$DATA_GOV_API_KEY``, or a
``DATA_GOV_API_KEY=...`` line in ``/etc/default/gps-datagov`` (the Pi's
secret file), and is sent as a header so it never lands in a URL or a log.

Usage::

    uv run tools/fetch_fbi_crime.py --out fbi-crime.json [--states WY CO] [--end-year 2025]
"""

from __future__ import annotations

import argparse
import json
import statistics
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
from common.datagov import KEY_NAME, resolve_api_key

API_ROOT = 'https://api.usa.gov/crime/fbi/cde'
DEFAULT_CACHE_DIR = Path.home() / '.cache' / 'gps-dashboard' / 'fbi-cde'

#: The two summary offenses pulled per agency (the API's slugs).
OFFENSES: tuple[str, ...] = ('violent-crime', 'property-crime')
#: Agency types that map onto a region: a city department onto its place, a
#: county sheriff onto its county. State police, campus, tribal and federal
#: agencies overlap those and are left out.
AGENCY_TYPES: frozenset[str] = frozenset({'City', 'County'})
#: First calendar year pulled — how far back the region tier's history goes.
START_YEAR = 2000
#: Shape of a ``calls.jsonl`` record; bump it when the reduced fields change.
RECORD_VERSION = 2
STATES: tuple[str, ...] = (
    'AL', 'AK', 'AZ', 'AR', 'CA', 'CO', 'CT', 'DE', 'DC', 'FL', 'GA', 'HI', 'ID', 'IL', 'IN',
    'IA', 'KS', 'KY', 'LA', 'ME', 'MD', 'MA', 'MI', 'MN', 'MS', 'MO', 'MT', 'NE', 'NV', 'NH',
    'NJ', 'NM', 'NY', 'NC', 'ND', 'OH', 'OK', 'OR', 'PA', 'RI', 'SC', 'SD', 'TN', 'TX', 'UT',
    'VT', 'VA', 'WA', 'WV', 'WI', 'WY',
)  # fmt: skip

#: A month under this fraction of the year's typical month reads as
#: unreported — judged only once the typical month reaches
#: :data:`GAP_MONTH_MEDIAN`, below which a zero month is ordinary.
GAP_MONTH_FRACTION = 0.1
GAP_MONTH_MEDIAN = 10.0
#: Zero months alone prove nothing — a department that files quarterly has
#: eight of them and a sound total — so a year with unreported-looking months
#: is dropped only when its rate is also under this fraction of the median of
#: the years within :data:`GAP_NEIGHBOUR_YEARS` of it ...
PARTIAL_YEAR_FRACTION = 0.75
#: ... or, with no such years to compare, when more months than this look
#: unreported.
MAX_UNFILED_MONTHS = 2
#: A year is dropped when its rate is this many times under or over the
#: median of the years within :data:`GAP_NEIGHBOUR_YEARS` of it — judged only
#: when it or those neighbours' median count reaches :data:`GAP_MIN_TYPICAL`.
GAP_RATIO = 4.0
GAP_NEIGHBOUR_YEARS = 3
GAP_MIN_TYPICAL = 40.0
#: ... or when its rate is under this fraction of the national one — judged
#: only when the national rate would mean :data:`GAP_MIN_EXPECTED` offenses
#: there, so it reaches the agencies with no neighbouring years to compare.
GAP_NATIONAL_FRACTION = 0.025
GAP_MIN_EXPECTED = 40.0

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


def year_span(
    end_year: int | None = None, start_year: int = START_YEAR, today: datetime | None = None
) -> list[int]:
    """The calendar years to hold: ``start_year`` through ``end_year``.

    Args:
        end_year: The last year to include; defaults to last calendar year
            (the newest one that can be complete).
        start_year: The first year to include.
        today: Clock override for tests.

    Returns:
        The years, ascending.
    """
    last = end_year if end_year is not None else (today or datetime.now(UTC)).year - 1
    return list(range(min(start_year, last), last + 1))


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
    """Group a ``MM-YYYY`` → value series' non-null values by calendar year, in month order."""
    grouped: dict[int, list[float]] = {year: [] for year in years}
    for month, value in sorted((series or {}).items(), key=lambda item: item[0][:2]):
        year = int(month[-4:]) if month[-4:].isdigit() else 0
        if year in grouped and isinstance(value, int | float):
            grouped[year].append(float(value))
    return grouped


def reduce_offense(
    payload: Mapping[str, Any], agency_name: str, years: Sequence[int]
) -> dict[str, Any]:
    """Boil one ``summarized/agency`` response down to per-year totals.

    A year is kept only when the agency has a count for all twelve months and
    a population — and it is kept month by month, because the API has no "did
    not report" marker: an unreported month reads as a zero, which only the
    monthly shape can tell from a quiet one (:func:`unreported_months`). The
    national rate rides in every response and is reduced to a yearly figure.

    Args:
        payload: The API response.
        agency_name: The agency's listed name — its key in the response.
        years: The calendar years the call asked for.

    Returns:
        ``{'years': {year: [monthly offenses, population]}, 'us': {year:
        rate}}`` with string year keys (it is stored as JSON); ``us`` is the
        national offenses per 100k for each complete year.
    """
    offenses = payload.get('offenses') or {}
    actuals = _by_year((offenses.get('actuals') or {}).get(f'{agency_name} Offenses'), years)
    population = _by_year(
        ((payload.get('populations') or {}).get('population') or {}).get(agency_name), years
    )
    us = _by_year((offenses.get('rates') or {}).get(f'{US_NAME} Offenses'), years)
    return {
        'years': {
            str(year): [[round(count) for count in actuals[year]], round(population[year][0])]
            for year in years
            if len(actuals[year]) == 12 and population[year] and population[year][0] > 0
        },
        'us': {str(year): sum(us[year]) for year in years if len(us[year]) == 12},
    }


def unreported_months(months: Sequence[float]) -> set[int]:
    """The months of one year that look as if nothing was filed, by position.

    The API fills an unreported month with a zero (or the trickle that did
    get filed) and has no flag for it; what gives it away is sitting far
    below the rest of its own year. The year's typical month is the median of
    its busier half, so a year filed only until August still has one.

    Args:
        months: The year's twelve monthly offense counts.

    Returns:
        Indexes into ``months``; empty when the counts are too small to tell
        a gap from a quiet month.
    """
    busier_half = sorted(months)[len(months) // 2 :]
    typical = statistics.median(busier_half)
    if typical < GAP_MONTH_MEDIAN:
        return set()
    return {i for i, count in enumerate(months) if count < typical * GAP_MONTH_FRACTION}


def _nearby_rate(totals: Mapping[int, Sequence[float]], year: int) -> tuple[float, float] | None:
    """The median count and rate of the years around ``year``.

    Falls back to every other year on file when fewer than two sit within
    :data:`GAP_NEIGHBOUR_YEARS`; None when even that is under two.
    """
    others = {other: pair for other, pair in totals.items() if other != year and pair[1] > 0}
    near = [pair for other, pair in others.items() if abs(other - year) <= GAP_NEIGHBOUR_YEARS]
    if len(near) < 2:
        near = list(others.values())
    if len(near) < 2:
        return None
    return statistics.median(c for c, _ in near), statistics.median(c / p for c, p in near)


def partial_years(years: Mapping[str, Sequence[Any]]) -> set[str]:
    """The years of one agency × offense that were only partly filed.

    Unreported-looking months are a symptom, not proof: New York filed
    quarterly for a decade, eight zero months a year around four sound
    totals. So the year's total decides — a year with such months is partial
    when it also falls short of the years around it.

    Args:
        years: Year → ``[monthly offenses, population]`` (a record's ``years``).

    Returns:
        The years to leave out.
    """
    raw = {int(y): (float(sum(months)), pop) for y, (months, pop) in years.items()}
    partial: set[str] = set()
    for year, (months, population) in years.items():
        unfiled = len(unreported_months(months))
        if not unfiled or population <= 0:
            continue
        nearby = _nearby_rate(raw, int(year))
        if nearby is None:
            short = unfiled > MAX_UNFILED_MONTHS
        else:
            short = sum(months) / population < nearby[1] * PARTIAL_YEAR_FRACTION
        if short:
            partial.add(year)
    return partial


def off_years(totals: Mapping[str, Sequence[float]], us: Mapping[str, float]) -> set[str]:
    """The years of one agency × offense whose total cannot be believed.

    Two shapes: a year far off the years around it (a department that filed
    a trickle all year, or a mis-keyed count), and a year at next to nothing
    of the national rate where nothing else is on file to compare with. Small
    counts prove nothing either way and are left alone.

    Args:
        totals: Year → ``[offenses, population]``.
        us: Year → the national offenses per 100k.

    Returns:
        The years to leave out.
    """
    off: set[str] = set()
    for year, (count, population) in totals.items():
        expected = population * us.get(year, 0.0) / 100_000
        if expected >= GAP_MIN_EXPECTED and count < expected * GAP_NATIONAL_FRACTION:
            off.add(year)
    whole = {int(y): pair for y, pair in totals.items() if y not in off and pair[1] > 0}
    for this, (count, population) in whole.items():
        nearby = _nearby_rate(whole, this)
        if nearby is None:
            continue
        typical_count, typical_rate = nearby
        if max(count, typical_count) < GAP_MIN_TYPICAL or typical_rate <= 0:
            continue
        rate = count / population
        if rate * GAP_RATIO < typical_rate or rate > typical_rate * GAP_RATIO:
            off.add(str(this))
    return off


def agency_totals(
    records: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, list[float]]]:
    """One agency's believable yearly totals per offense.

    A year that is partial (:func:`partial_years`) or off (:func:`off_years`)
    for either offense is dropped for both — a department that did not file
    its thefts did not file its assaults, and the thefts are the count large
    enough to show it.

    Args:
        records: Offense → its ``calls.jsonl`` record.

    Returns:
        Offense → year → ``[offenses, population]``.
    """
    totals: dict[str, dict[str, list[float]]] = {}
    dropped: set[str] = set()
    for offense, record in records.items():
        years = record.get('years') or {}
        partial = partial_years(years)
        whole = {y: [sum(months), pop] for y, (months, pop) in years.items() if y not in partial}
        totals[offense] = whole
        dropped |= partial | off_years(whole, record.get('us') or {})
    return {
        offense: {year: pair for year, pair in whole.items() if year not in dropped}
        for offense, whole in totals.items()
    }


def needed_window(record: Mapping[str, Any] | None, years: Sequence[int]) -> tuple[int, int] | None:
    """The year range still to ask one agency × offense for.

    Args:
        record: What is on disk for it (``from``/``to`` = the years already
            asked for), or None.
        years: The years wanted.

    Returns:
        ``(first, last)`` to request, or None when the record covers
        ``years``. A record that starts too late is re-pulled whole; one that
        ends too early is extended from its last year (asked again on
        purpose — late reports revise the newest year).
    """
    if record is None or record['from'] > years[0]:
        return years[0], years[-1]
    if record['to'] >= years[-1]:
        return None
    return max(int(record['to']), years[0]), years[-1]


def merge_record(
    old: Mapping[str, Any] | None,
    reduced: Mapping[str, Any],
    ori: str,
    offense: str,
    window: tuple[int, int],
) -> dict[str, Any]:
    """Fold a freshly reduced call into the record on disk.

    Years inside ``window`` are replaced by the new call's (a year the agency
    has since stopped reporting drops out); years outside it are kept.

    Args:
        old: The existing record, or None.
        reduced: :func:`reduce_offense` output for the new call.
        ori: The agency's ORI.
        offense: The offense slug.
        window: The ``(first, last)`` years the new call asked for.

    Returns:
        The merged record: ``v``, ``ori``, ``offense``, ``from``, ``to``,
        ``years``, ``us``.
    """
    lo, hi = window

    def keep(series: Mapping[str, Any]) -> dict[str, Any]:
        """The old entries outside the re-asked window."""
        return {y: v for y, v in series.items() if not lo <= int(y) <= hi}

    merged_years = {**keep((old or {}).get('years') or {}), **reduced['years']}
    merged_us = {**keep((old or {}).get('us') or {}), **reduced['us']}
    return {
        'v': RECORD_VERSION,
        'ori': ori,
        'offense': offense,
        'from': min(lo, int(old['from'])) if old else lo,
        'to': max(hi, int(old['to'])) if old else hi,
        'years': dict(sorted(merged_years.items())),
        'us': dict(sorted(merged_us.items())),
    }


def compile_output(
    agencies: Iterable[Mapping[str, Any]],
    done: Mapping[tuple[str, str], Mapping[str, Any]],
    years: Sequence[int],
) -> dict[str, Any]:
    """Assemble the transfer document from the agency list and the records.

    Args:
        agencies: :func:`parse_agencies` records.
        done: ``(ori, offense)`` → record.
        years: The years wanted; anything else on disk is left out.

    Returns:
        ``{'years', 'generated_at', 'us', 'agencies'}`` — ``years`` is
        ``[first, last]``; ``us`` is offense → year → national rate per 100k;
        each agency carries offense → year → ``[offenses, population]`` for
        its :func:`agency_totals` years. Agencies left with no year are left
        out.
    """
    wanted = {str(year) for year in years}
    us: dict[str, dict[str, float]] = {}
    rows: list[dict[str, Any]] = []
    for agency in agencies:
        records = {
            offense: record
            for offense in OFFENSES
            if (record := done.get((agency['ori'], offense))) is not None
        }
        for offense, record in records.items():
            national = {y: v for y, v in (record.get('us') or {}).items() if y in wanted}
            if len(national) > len(us.get(offense, {})):
                us[offense] = national
        offenses = {
            offense: complete
            for offense, totals in agency_totals(records).items()
            if (complete := {y: pair for y, pair in totals.items() if y in wanted})
        }
        if offenses:
            rows.append({**agency, 'offenses': offenses})
    return {
        'years': [years[0], years[-1]],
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


def load_progress(path: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """Read the records already on disk.

    Each landed call appends its merged record, so the last line for an
    agency × offense is the current one. Records of another
    :data:`RECORD_VERSION` are ignored, which makes the next run fetch them
    again in the current shape.

    Args:
        path: The ``calls.jsonl`` file (missing = nothing done).

    Returns:
        ``(ori, offense)`` → record.
    """
    done: dict[tuple[str, str], dict[str, Any]] = {}
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return done
    for line in lines:
        try:
            record = json.loads(line)
            if record.get('v') == RECORD_VERSION:
                done[(record['ori'], record['offense'])] = record
        except (ValueError, KeyError, TypeError):
            continue  # a torn last line from a killed run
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
    """Pull every agency × offense's missing years, appending each to the progress file.

    Ctrl+C cancels the queued calls, reports what landed and exits 130 —
    everything already appended is kept for the next run.

    Args:
        client: The API client.
        agencies: The agencies to cover.
        years: The years wanted.
        progress_path: The append-only ``calls.jsonl``.

    Returns:
        ``(ori, offense)`` → record, old and new.
    """
    done = load_progress(progress_path)
    todo = [
        (agency, offense, window)
        for agency in agencies
        for offense in OFFENSES
        if (window := needed_window(done.get((agency['ori'], offense)), years)) is not None
    ]
    covered = len(agencies) * len(OFFENSES) - len(todo)
    print(
        f'{covered:,} agency × offense records up to date, {len(todo):,} calls to make', flush=True
    )
    if not todo:
        return done

    def pull(agency: Mapping[str, Any], offense: str, window: tuple[int, int]) -> dict[str, Any]:
        """One agency × offense call for one year window, merged into its record."""
        asked = list(range(window[0], window[1] + 1))
        payload = client.get(
            f'summarized/agency/{agency["ori"]}/{offense}',
            {'from': f'01-{window[0]}', 'to': f'12-{window[1]}'},
        )
        reduced = reduce_offense(payload, agency['name'], asked)
        return merge_record(
            done.get((agency['ori'], offense)), reduced, agency['ori'], offense, window
        )

    failed = 0
    started = time.monotonic()
    progress_path.parent.mkdir(parents=True, exist_ok=True)
    with (
        progress_path.open('a', buffering=1) as log,
        ThreadPoolExecutor(max_workers=WORKERS) as pool,
    ):
        futures: dict[Future[dict[str, Any]], tuple[str, str]] = {
            pool.submit(pull, agency, offense, window): (agency['ori'], offense)
            for agency, offense, window in todo
        }
        try:
            for n, future in enumerate(as_completed(futures), start=1):
                ori, offense = futures[future]
                try:
                    record = future.result()
                except requests.RequestException as exc:
                    failed += 1
                    print(f'  {ori} {offense}: {exc}', flush=True)
                    continue
                done[(ori, offense)] = record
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
                f'\nInterrupted. {len(done):,} records on disk ({failed} failed); '
                're-run to resume.',
                file=sys.stderr,
            )
            pool.shutdown(wait=False, cancel_futures=True)
            sys.exit(INTERRUPTED_EXIT)
    if failed:
        print(f'{failed} calls failed — re-run to retry them', flush=True)
    return done


def run(args: argparse.Namespace) -> int:
    """List agencies, pull the missing years, and write the transfer file.

    Args:
        args: Parsed arguments.

    Returns:
        A process exit code (1 when some calls failed, so a chunk run reads
        as incomplete rather than silently thin).
    """
    client = Client(resolve_api_key(args.api_key))
    cache = Path(args.cache_dir)
    years = year_span(args.end_year, args.start_year)
    states = [s.upper() for s in args.states] if args.states else list(STATES)
    print(f'Holding {years[0]}-{years[-1]} for {len(states)} states', flush=True)
    agencies = fetch_agencies(client, states, cache)
    print(f'{len(agencies):,} city + county agencies', flush=True)
    done = fetch_offenses(client, agencies, years, cache / 'calls.jsonl')
    output = compile_output(agencies, done, years)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    part = out.with_name(out.name + '.part')
    part.write_text(json.dumps(output, separators=(',', ':')))
    part.replace(out)
    missing = sum(
        needed_window(done.get((a['ori'], o)), years) is not None
        for a in agencies
        for o in OFFENSES
    )
    newest = {o: round(series[max(series)], 1) for o, series in output['us'].items() if series}
    print(
        f'Wrote {out}: {len(output["agencies"]):,} agencies with a complete year, '
        f'newest national rates {newest}',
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
    parser.add_argument('--end-year', type=int, help='Last year held (default: last year)')
    parser.add_argument(
        '--start-year', type=int, default=START_YEAR, help=f'First year held (default {START_YEAR})'
    )
    parser.add_argument('--cache-dir', default=str(DEFAULT_CACHE_DIR), help='Resume cache')
    parser.add_argument('--api-key', help=f'api.data.gov key (else ${KEY_NAME} or the env file)')
    return parser.parse_args(argv)


def main() -> int:
    """Entry point: parse args and run the pull."""
    return run(parse_args())


if __name__ == '__main__':
    run_cli(main)
