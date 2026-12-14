"""Import FBI crime rates into the sidecar's region tier.

Reads the transfer file ``tools/fetch_fbi_crime.py`` writes (offense counts
and served population per law-enforcement agency per year) and turns it into
``violent_crime`` / ``property_crime`` figures (source ``fbi``, offenses per
100,000 residents per year): the current figure in ``region_stats``, pooled
over the newest :data:`POOL_YEARS` years, and one row per year in
``region_series``. Only the ``fbi`` rows are replaced; the regions and town
links are the town-stats importer's (``tools/import_town_stats.py``), which
must have run first.

The FBI reports per agency, not per area, so the mapping is the work here:

* A **city** agency belongs to the region of the GeoNames town it is named
  for ("Powell Police Department" → Powell), found by name + state and
  confirmed by county or distance.
* A **county**'s figure pools *every* city and county agency in it. A
  sheriff's own counts cover only the unincorporated part, so alone they
  misdescribe the county.
* Metros and states pool their counties; the national rate is the FBI's own.

A region whose pooled agencies serve fewer than :data:`MIN_POPULATION`
residents gets no row — a handful of offenses in a tiny town is noise — and a
read then walks up to the county's pooled figure. The same floor applies to
each year of the history.

Usage::

    uv run tools/import_fbi_crime.py --fbi-crime fbi-crime.json [--dry-run] [--force]
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from api.db import US_REGION_ID, get_connection, init_db, now_canonical, region_id
from common.cli import run_cli
from common.geo import haversine_m
from tools.fetch_fbi_crime import GAP_NEIGHBOUR_YEARS, off_years
from tools.import_town_stats import Town, county_key, norm_name, read_towns

SOURCE_FBI = 'fbi'
#: Region-id prefixes a town can start at with figures of its own.
TOWN_LEVEL: tuple[str, ...] = ('place:', 'cousub:')
#: The fetch tool's offense slug → the region metric it becomes.
OFFENSE_METRICS: dict[str, str] = {
    'violent-crime': 'violent_crime',
    'property-crime': 'property_crime',
}
#: Newest calendar years pooled into the current figure — one year of a small
#: town's counts is mostly noise.
POOL_YEARS = 3
#: Mean residents served, across the pooled years, below which a region gets
#: no crime row of its own.
MIN_POPULATION = 2500.0
#: A city agency's coordinates must fall this close to the town it is matched
#: to when the county cannot confirm the match, km.
MATCH_MAX_KM = 40.0
#: A region's year needs this fraction of the residents its neighbouring
#: years cover — under it, the department that carries the region did not
#: report.
COVERAGE_FRACTION = 0.5
SANITY_FLOOR = 0.5
SANITY_MIN_ROWS = 100

_AGENCY_TAIL = re.compile(
    r'\s+(?:Metropolitan |Metro |Consolidated |Regional )?'
    r'(?:Police|Bureau of Police|Division of Police|Department of Police|Public Safety'
    r'|Department of Public Safety|Marshal|Town Marshal|Constable).*$',
    re.IGNORECASE,
)
_AGENCY_HEAD = re.compile(r'^(?:Metropolitan|Metro)\s+', re.IGNORECASE)
_MUNICIPAL_WORD = re.compile(r'\s+(?:City|Town|Village|Borough|Boro|Township|Twp)$', re.IGNORECASE)


@dataclass(frozen=True)
class Pool:
    """Pooled offenses and the resident-years they were counted over.

    Attributes:
        count: Offenses.
        person_years: Sum of the served population over the counted years.
        years: The most years any contributing agency counted (for the mean
            population).
    """

    count: float = 0.0
    person_years: float = 0.0
    years: int = 0

    def plus(self, other: Pool) -> Pool:
        """This pool with another agency's totals added."""
        return Pool(
            self.count + other.count,
            self.person_years + other.person_years,
            max(self.years, other.years),
        )

    @property
    def population(self) -> float:
        """Mean residents served per year."""
        return self.person_years / self.years if self.years else 0.0

    @property
    def rate(self) -> float:
        """Offenses per 100,000 residents per year."""
        return self.count / self.person_years * 100_000.0 if self.person_years else 0.0


@dataclass
class Build:
    """One import's rows and report.

    Attributes:
        stats: ``(region_id, metric, source, value, period)`` rows — the
            current figure.
        series: ``(region_id, metric, source, period, value)`` rows — one
            per year.
        report: Counters for the run summary.
    """

    stats: list[tuple[str, str, str, float, str]] = field(default_factory=list)
    series: list[tuple[str, str, str, str, float]] = field(default_factory=list)
    report: Counter[str] = field(default_factory=Counter)


class SanityFloorError(RuntimeError):
    """The incoming crime rows are implausibly few next to the existing ones."""


def agency_town_names(agency_name: str) -> list[str]:
    """The town names a city agency's name could stand for, likeliest first.

    ``'Powell Police Department'`` → ``['Powell', 'Powell City']``;
    ``'Ambler Borough Police Department, Montgomery County'`` leads with
    ``'Ambler Borough'`` then ``'Ambler'``; ``'Charlotte-Mecklenburg Police
    Department'`` also offers ``'Charlotte'``. The looser forms are safe
    because a match still has to be confirmed by county or distance.

    Args:
        agency_name: The FBI's agency name.

    Returns:
        Candidate names without duplicates; empty when the name has no
        recognisable police-agency tail.
    """
    base, n = _AGENCY_TAIL.subn('', agency_name.strip())
    base = _AGENCY_HEAD.sub('', base.strip(' ,')).strip()
    if not n or not base:
        return []
    short = _MUNICIPAL_WORD.sub('', base).strip()
    lead = re.split(r'[-/]', short, maxsplit=1)[0].strip()
    names = [base, short, lead, f'{short} City']
    return list(dict.fromkeys(name for name in names if name))


def agency_years(agency: Mapping[str, Any]) -> dict[str, dict[int, Pool]]:
    """One agency's yearly pools per metric.

    Args:
        agency: A transfer-file agency record (offense → year → ``[offenses,
            population]``).

    Returns:
        Metric → year → one-year pool, for the years with a population.
    """
    out: dict[str, dict[int, Pool]] = {}
    for offense, metric in OFFENSE_METRICS.items():
        years: dict[int, Pool] = {}
        for year, pair in ((agency.get('offenses') or {}).get(offense) or {}).items():
            if str(year).isdigit() and len(pair) == 2 and pair[1] > 0:
                years[int(year)] = Pool(float(pair[0]), float(pair[1]), 1)
        if years:
            out[metric] = years
    return out


def pool_recent(years: Mapping[int, Pool], newest: int) -> Pool:
    """Pool a region's newest :data:`POOL_YEARS` years into its current figure.

    Args:
        years: Year → that year's pool.
        newest: The last year of the transfer file.

    Returns:
        The combined pool, ``years`` = how many of the window's years had data.
    """
    window = [years[y] for y in range(newest - POOL_YEARS + 1, newest + 1) if y in years]
    return Pool(sum(p.count for p in window), sum(p.person_years for p in window), len(window))


def believable_years(years: Mapping[int, Pool]) -> dict[int, Pool]:
    """A region's years without the ones that are a change of cast, not of crime.

    The fetch tool already dropped each agency's bad years, which leaves a
    second problem for a region that pools several agencies: in a year its
    main department is missing, the pool is whoever else reported. Such a
    year covers far fewer residents than the years around it, or — where the
    stand-ins serve as many — reads far off them. A lasting change (a
    department that stopped reporting for good) moves the years around it
    too, and stays.

    Args:
        years: Year → the region's pool for it.

    Returns:
        ``years`` without the years under :data:`COVERAGE_FRACTION` of the
        median residents of the years within
        :data:`tools.fetch_fbi_crime.GAP_NEIGHBOUR_YEARS`, then without the
        :func:`tools.fetch_fbi_crime.off_years` of what is left.
    """
    covered: dict[int, Pool] = {}
    for year, pool in years.items():
        near = [
            other.person_years
            for other_year, other in years.items()
            if other_year != year and abs(other_year - year) <= GAP_NEIGHBOUR_YEARS
        ]
        if not near or pool.person_years >= statistics.median(near) * COVERAGE_FRACTION:
            covered[year] = pool
    off = off_years({str(y): [pool.count, pool.person_years] for y, pool in covered.items()}, {})
    return {year: pool for year, pool in covered.items() if str(year) not in off}


def match_city_agency(
    agency: Mapping[str, Any],
    towns: Mapping[tuple[str, str], Sequence[Town]],
    town_county: Mapping[str, str],
    agency_counties: Sequence[str],
) -> Town | None:
    """Find the town a city agency polices.

    Candidates share the agency's state and one of its
    :func:`agency_town_names`. A candidate in one of the agency's own
    counties wins (the most populous, if several); otherwise the agency's
    coordinates must put it within :data:`MATCH_MAX_KM` of the nearest
    candidate.

    Args:
        agency: A transfer-file agency record.
        towns: Towns keyed by (state, normalised name).
        town_county: Town ``source_id`` → its county region id.
        agency_counties: The agency's county region ids.

    Returns:
        The matched town, or None.
    """
    for name in agency_town_names(agency.get('name') or ''):
        candidates = towns.get((agency.get('state') or '', norm_name(name)), ())
        if not candidates:
            continue
        in_county = [t for t in candidates if town_county.get(t.source_id) in agency_counties]
        if in_county:
            return max(in_county, key=lambda t: t.population)
        lat, lon = agency.get('lat'), agency.get('lon')
        if lat is None or lon is None:
            continue
        distance_m, nearest = min(
            ((haversine_m(lat, lon, t.lat, t.lon), t) for t in candidates), key=lambda p: p[0]
        )
        if distance_m <= MATCH_MAX_KM * 1000.0:
            return nearest
    return None


def wider_regions(start: str, regions: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """The county and metro above a town's starting region.

    The FBI lists a few city agencies with no county ("NOT SPECIFIED" — New
    York's and Washington's departments among them); the town they were
    matched to says where they are instead, so their counts still reach the
    metro (and the county, where the town has one).

    Args:
        start: The matched town's starting region id ('' when unmatched).
        regions: Region id → its ``regions`` row.

    Returns:
        The county region id (if the chain has one) and the metro region id
        (if any region of the chain names one), in that order.
    """
    county: str | None = None
    metro: str | None = None
    rid: str | None = start
    while rid and rid in regions:
        row = regions[rid]
        if county is None and row['kind'] == 'county':
            county = rid
        metro = metro or row.get('metro_id')
        rid = row.get('parent_id')
    return [found for found in (county, metro) if found]


def build(
    document: Mapping[str, Any],
    towns: Sequence[Town],
    town_regions: Mapping[str, str],
    regions: Mapping[str, Mapping[str, Any]],
) -> Build:
    """Map the agencies onto regions and pool their rates.

    Args:
        document: The fetch tool's transfer document.
        towns: The US settlements (:func:`tools.import_town_stats.read_towns`).
        town_regions: Town ``source_id`` → starting region id.
        regions: Region id → its ``regions`` row (``kind``, ``name``,
            ``parent_id``, ``metro_id``).

    Returns:
        The ``fbi`` stat + series rows and the run report.
    """
    out = Build()
    newest = int((document.get('years') or [0, 0])[1])
    period = f'{newest - POOL_YEARS + 1}-{newest}'
    state_fips = {
        t.state: rid.split(':', 1)[1][:2]
        for t in towns
        if (rid := town_regions.get(t.source_id, '')).startswith(TOWN_LEVEL + ('county:', 'state:'))
    }
    counties: dict[tuple[str, str], str] = {
        (rid.split(':', 1)[1][:2], county_key(row['name'])): rid
        for rid, row in regions.items()
        if row['kind'] == 'county'
    }
    towns_by_name: dict[tuple[str, str], list[Town]] = defaultdict(list)
    town_county: dict[str, str] = {}
    for town in towns:
        towns_by_name[(town.state, norm_name(town.name))].append(town)
        fips = state_fips.get(town.state)
        if fips and town.county:
            town_county[town.source_id] = region_id('county', fips + town.county)

    pooled: dict[tuple[str, str], dict[int, Pool]] = defaultdict(dict)
    for agency in document.get('agencies') or ():
        yearly = agency_years(agency)
        if not yearly:
            continue
        out.report[f'agencies {agency.get("type")}'] += 1
        fips = state_fips.get(agency.get('state') or '')
        county_ids = [
            counties[key]
            for part in str(agency.get('counties') or '').split(',')
            if fips and (key := (fips, county_key(part))) in counties
        ]
        targets: list[str] = []
        if county_ids:
            county = county_ids[0]
            targets.append(county)
            metro = regions[county].get('metro_id')
            if metro:
                targets.append(metro)
        else:
            out.report['agencies without a county'] += 1
        if fips:
            targets.append(region_id('state', fips))
        if agency.get('type') == 'City':
            policed = match_city_agency(agency, towns_by_name, town_county, county_ids)
            start = town_regions.get(policed.source_id, '') if policed else ''
            if not county_ids:
                targets.extend(wider_regions(start, regions))
            if start.startswith(TOWN_LEVEL):
                targets.append(start)
                out.report['city agencies matched to a town'] += 1
        for target in targets:
            for metric, years in yearly.items():
                slot = pooled[(target, metric)]
                for year, pool in years.items():
                    slot[year] = slot[year].plus(pool) if year in slot else pool

    for (rid, metric), years in sorted(pooled.items()):
        kind = regions[rid]['kind'] if rid in regions else ''
        if not kind:
            continue
        years = believable_years(years)
        for year, pool in sorted(years.items()):
            if pool.population >= MIN_POPULATION:
                out.series.append((rid, metric, SOURCE_FBI, str(year), pool.rate))
        recent = pool_recent(years, newest)
        if recent.population < MIN_POPULATION:
            out.report[f'{kind} under the population floor'] += 1
            continue
        out.stats.append((rid, metric, SOURCE_FBI, recent.rate, period))
        out.report[f'{kind} rows'] += 1
    for offense, national in (document.get('us') or {}).items():
        us_metric = OFFENSE_METRICS.get(offense)
        if not us_metric or US_REGION_ID not in regions:
            continue
        rates = {int(y): float(v) for y, v in national.items() if str(y).isdigit() and v}
        for year, rate in sorted(rates.items()):
            out.series.append((US_REGION_ID, us_metric, SOURCE_FBI, str(year), rate))
        window = [rates[y] for y in range(newest - POOL_YEARS + 1, newest + 1) if y in rates]
        if window:
            out.stats.append(
                (US_REGION_ID, us_metric, SOURCE_FBI, sum(window) / len(window), period)
            )
    return out


def check_sanity_floor(conn: sqlite3.Connection, incoming: int) -> None:
    """Guard the replace against a gutted transfer file.

    Args:
        conn: An open connection with the sidecar attached.
        incoming: Crime rows the run would write.

    Raises:
        SanityFloorError: When ``incoming`` is under :data:`SANITY_FLOOR` of
            the existing ``fbi`` rows (``--force`` skips the check).
    """
    existing = conn.execute(
        'SELECT count(*) FROM places_db.region_stats WHERE source = ?', (SOURCE_FBI,)
    ).fetchone()[0]
    if existing >= SANITY_MIN_ROWS and incoming < existing * SANITY_FLOOR:
        raise SanityFloorError(
            f'Sanity floor: {incoming:,} crime rows would replace {existing:,}; '
            'refusing. --force overrides.'
        )


def write(conn: sqlite3.Connection, built: Build, force: bool = False) -> None:
    """Replace the ``fbi`` rows of ``region_stats`` + ``region_series`` in one transaction.

    Args:
        conn: An open, initialised connection with the sidecar attached.
        built: The rows to write.
        force: Skip the sanity floor.

    Raises:
        SanityFloorError: See :func:`check_sanity_floor`.
    """
    if not force:
        check_sanity_floor(conn, len(built.stats))
    synced_at = now_canonical()
    with conn:
        conn.execute('DELETE FROM places_db.region_stats WHERE source = ?', (SOURCE_FBI,))
        conn.executemany(
            'INSERT OR REPLACE INTO places_db.region_stats '
            '(region_id, metric, source, value, period, synced_at) VALUES (?, ?, ?, ?, ?, ?)',
            [(*row, synced_at) for row in built.stats],
        )
        conn.execute('DELETE FROM places_db.region_series WHERE source = ?', (SOURCE_FBI,))
        conn.executemany(
            'INSERT OR REPLACE INTO places_db.region_series '
            '(region_id, metric, source, period, value) VALUES (?, ?, ?, ?, ?)',
            built.series,
        )


def town_coverage(built: Build, town_regions: Mapping[str, str]) -> Counter[str]:
    """Count linked towns by whether their own starting region got a crime row.

    Args:
        built: The finished build.
        town_regions: Town ``source_id`` → starting region id.

    Returns:
        ``'own'`` / ``'wider'`` town counts for the violent-crime metric.
    """
    have = {rid for rid, metric, *_ in built.stats if metric == 'violent_crime'}
    return Counter('own' if rid in have else 'wider' for rid in town_regions.values())


def print_report(built: Build, coverage: Counter[str], n_agencies: int) -> None:
    """Print the run summary.

    Args:
        built: The finished build.
        coverage: :func:`town_coverage` counts.
        n_agencies: Agencies in the transfer file.
    """
    report = built.report
    cities = report['agencies City']
    matched = report['city agencies matched to a town']
    print(
        f'{n_agencies:,} agencies in the file · {cities:,} city + '
        f'{report["agencies County"]:,} county with usable data',
        flush=True,
    )
    if cities:
        print(f'City agencies matched to a town: {matched:,} ({100 * matched / cities:.1f}%)')
    for kind in ('place', 'cousub', 'county', 'metro', 'state'):
        print(
            f'  {kind:6} {report[f"{kind} rows"]:6,} rows · '
            f'{report[f"{kind} under the population floor"]:,} under the floor',
            flush=True,
        )
    total = sum(coverage.values())
    if total:
        print(
            f'Towns with a crime figure of their own: {coverage["own"]:,} of {total:,} '
            f'({100 * coverage["own"] / total:.1f}%) — the rest read a wider region',
            flush=True,
        )


def read_regions(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Read the ``regions`` table.

    Args:
        conn: An open connection with the sidecar attached.

    Returns:
        Region id → row dict.
    """
    rows: Iterable[sqlite3.Row] = conn.execute(
        'SELECT region_id, kind, name, parent_id, metro_id FROM places_db.regions'
    )
    return {row['region_id']: dict(row) for row in rows}


def run(args: argparse.Namespace) -> int:
    """Read the transfer file, build the crime rows, and (unless dry-run) write them.

    Args:
        args: Parsed arguments.

    Returns:
        A process exit code.
    """
    path = Path(args.fbi_crime)
    if not path.exists():
        print(f'Transfer file not found: {path}', file=sys.stderr)
        return 1
    document = json.loads(path.read_text())
    agencies = document.get('agencies') or []
    if not agencies or not document.get('us') or not document.get('years'):
        print(f'{path}: no agencies, national rates or year span — not writing.', file=sys.stderr)
        return 1
    conn = get_connection()
    init_db(conn)
    regions = read_regions(conn)
    town_regions = {
        row['source_id']: row['region_id']
        for row in conn.execute('SELECT source_id, region_id FROM places_db.town_regions')
    }
    if not regions or not town_regions:
        print('No regions in the sidecar — run the town-stats import first.', file=sys.stderr)
        return 1
    built = build(document, read_towns(conn), town_regions, regions)
    print_report(built, town_coverage(built, town_regions), len(agencies))
    if args.dry_run:
        print('Dry run — not writing.', flush=True)
        return 0
    try:
        write(conn, built, force=args.force)
    except SanityFloorError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    import api.db

    print(
        f'Loaded {len(built.stats):,} current + {len(built.series):,} yearly crime rows '
        f'into {api.db.places_db_path()}',
        flush=True,
    )
    return 0


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: Argument list (defaults to ``sys.argv``).

    Returns:
        The parsed namespace.
    """
    parser = argparse.ArgumentParser(description=(__doc__ or '').split('\n', 1)[0])
    parser.add_argument('--fbi-crime', required=True, help='Transfer file (fbi-crime.json)')
    parser.add_argument('--dry-run', action='store_true', help='Report without writing')
    parser.add_argument('--force', action='store_true', help='Skip the sanity floor')
    parser.add_argument('--db', help='Main SQLite DB path override')
    parser.add_argument('--places-db', help='Places sidecar path override')
    return parser.parse_args(argv)


def main() -> int:
    """Entry point: parse args, set the DB paths, run the importer."""
    args = parse_args()
    import api.db

    api.db.apply_path_overrides(args.db, args.places_db)
    return run(args)


if __name__ == '__main__':
    run_cli(main)
