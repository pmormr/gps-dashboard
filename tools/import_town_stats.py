"""Import area statistics (income, home value) for the Drive HUD's town readout.

Rebuilds the sidecar's region tier (``regions`` / ``region_stats`` /
``town_regions`` — see ``api/db.py``) from local copies of public bulk files.
Everything is a full replace in one sidecar transaction; nothing here reaches
the network.

Sources (all US-only; Canadian and Mexican towns get no stats):

* **ACS 5-year table-based summary files** (``--acs-income`` B19013 median
  household income, ``--acs-home-value`` B25077 median home value) — one
  pipe-delimited ``.dat`` per table carrying every geography, keyless.
* **Census Gazetteer** place, county-subdivision + county files
  (``--gaz-places``, ``--gaz-cousubs``, ``--gaz-counties``) — names, internal
  points and land area, used to match a GeoNames settlement to its Census
  place, or to its township / New England town when it is not a place.
* **Census CBSA delineation file** (``--cbsa``, ``list1_<year>.xlsx``) —
  county → metro/micropolitan area.
* **Zillow ZHVI all-homes** city / county / metro / state CSVs
  (``--zillow-city`` …) — "typical home value"; only the latest month is kept.

* **GSA lodging per diem** (``--perdiem``, optional) — the federal lodging
  allowance by calendar month for each rate area (one or more counties), with
  the standard rate for everywhere else; a cost-of-visiting figure whose
  monthly swing shows the tourist season.
* **College Scorecard** (``--colleges``, optional) — operating institutions
  with enrolment and coordinates, pooled per town (the college-town flag).

The two optional sources need an api.data.gov key to download; when a file is
not given, that source's existing rows are left in place.

The towns are the GeoNames settlements already in the sidecar
(``source = 'geonames'``); their ``admin1Code``/``admin2Code`` details give the
state and county, so the GeoNames import must have run with those keys.

Matching a town to a Census place is by normalised name + state, nearest
candidate, inside a distance cut scaled to the place's own size (a sprawling
city's internal point sits far from the GeoNames point). A town that is no
Census place is tried against the active county subdivisions of its own
county (Edison, NJ is a township); what is left starts at its county.

Usage::

    uv run tools/import_town_stats.py --acs-income acsdt5y2024-b19013.dat \\
        --acs-home-value acsdt5y2024-b25077.dat --gaz-places 2024_Gaz_place_national.zip \\
        --gaz-cousubs 2024_Gaz_cousubs_national.zip \\
        --gaz-counties 2024_Gaz_counties_national.zip --cbsa list1_2023.xlsx \\
        --zillow-city City_zhvi.csv --zillow-county County_zhvi.csv \\
        --zillow-metro Metro_zhvi.csv --zillow-state State_zhvi.csv [--dry-run]
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import re
import sqlite3
import sys
import zipfile
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from api.db import US_REGION_ID, get_connection, init_db, now_canonical, region_id
from common.cli import run_cli
from common.geo import haversine_m

METRIC_INCOME = 'income'
METRIC_HOME_VALUE = 'home_value'
METRIC_STUDENTS = 'students'
SOURCE_ACS = 'acs'
SOURCE_ZILLOW = 'zillow'
SOURCE_GSA = 'gsa'
SOURCE_SCORECARD = 'scorecard'
#: The GSA table's month columns, in calendar order.
MONTHS: tuple[str, ...] = (
    'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec',
)  # fmt: skip
#: A college must sit this close to the town its mailing city names, km.
COLLEGE_MATCH_KM = 30.0
#: How far a campus-only mailing city looks for the real town beside it, km.
COLLEGE_NEIGHBOUR_KM = 5.0

#: Smallest distance cut for a town → Census place match, km.
MATCH_MIN_KM = 5.0
#: The cut grows with the place: this many equivalent-circle radii + a margin.
MATCH_RADIUS_FACTOR = 1.5
MATCH_MARGIN_KM = 3.0
#: A place whose name is unique in its state may match a large town from this
#: far — a city's Census internal point can sit well offshore (San Francisco's
#: is ~54 km out, at the Farallones).
MATCH_UNIQUE_KM = 60.0
MATCH_UNIQUE_MIN_POPULATION = 25_000

#: GeoNames names that differ from the Census place name, keyed by
#: (state, normalised GeoNames name).
PLACE_ALIASES: dict[tuple[str, str], str] = {
    ('CA', 'ventura'): 'san buenaventura ventura',
    ('GA', 'macon'): 'macon bibb county',
    ('HI', 'honolulu'): 'urban honolulu',
    ('ID', 'boise'): 'boise city',
    ('NY', 'new york city'): 'new york',
}
#: Places made of whole counties: the place's parent is its state, and each
#: listed county's parent is the place (a New York borough is a county).
PLACE_OVER_COUNTIES: dict[str, tuple[str, ...]] = {
    '3651000': ('36005', '36047', '36061', '36081', '36085'),
}

#: Refuse a replace that would leave fewer than this share of the linked towns.
SANITY_FLOOR = 0.5
SANITY_MIN_ROWS = 100
#: A Zillow series whose last value is older than this many months is skipped.
ZILLOW_MAX_LAG_MONTHS = 3

_BALANCE = re.compile(r'\s*\(balance\)$')
_GOVERNMENT = re.compile(
    r'\s+(unified government|consolidated government|metropolitan government'
    r'|metro government|urban county)$'
)
_LSAD = re.compile(
    r'\s+(city and borough|municipality|comunidad|zona urbana|township|corporation'
    r'|city|town|village|borough|CDP)$'
)
_COUSUB_LSAD = re.compile(
    r'\s+(charter township|township|town|plantation|city|village|borough|gore|grant'
    r'|location|purchase)$',
    re.IGNORECASE,
)
_ACS_GEO = re.compile(
    r'^(?:(0100000US)|0400000US(\d{2})|0500000US(\d{5})|0600000US(\d{10})|1600000US(\d{7})'
    r'|310[A-Z0-9]{4}US(\d{5}))$'
)
_COUNTY_WORD = re.compile(
    r'\s+(?:county|parish|borough|census area|municipality|city and borough|municipio)$'
)
_ACS_YEAR = re.compile(r'5y(\d{4})', re.IGNORECASE)
_XLSX_NS = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'


@dataclass(frozen=True)
class Town:
    """One US GeoNames settlement from the sidecar.

    Attributes:
        source_id: The GeoNames id (``places.source_id``).
        name: Settlement name.
        state: USPS state code (GeoNames ``admin1_code``).
        state_name: The state's display name, when the importer stored one.
        county: Three-digit county FIPS (GeoNames ``admin2_code``), or ''.
        lat: Latitude.
        lon: Longitude.
        population: Resident count.
    """

    source_id: str
    name: str
    state: str
    state_name: str
    county: str
    lat: float
    lon: float
    population: int


@dataclass(frozen=True)
class CensusPlace:
    """One Census place — or county subdivision — from the Gazetteer.

    Attributes:
        geoid: Seven-digit place GEOID (state FIPS + place code), or a
            county subdivision's ten digits (state + county + subdivision).
        name: Name without its legal/statistical suffix ("Leadville").
        state: USPS state code.
        lat: Internal-point latitude.
        lon: Internal-point longitude.
        radius_km: Radius of a circle with the place's land + water area.
    """

    geoid: str
    name: str
    state: str
    lat: float
    lon: float
    radius_km: float


@dataclass(frozen=True)
class ZillowRow:
    """One Zillow region's latest typical home value.

    Attributes:
        name: Zillow's ``RegionName``.
        state: USPS state code ('' in the metro/state files' national row).
        county_name: ``CountyName`` (city file only), else ''.
        county_fips: Five-digit county FIPS (county file only), else ''.
        kind: Zillow's ``RegionType`` (``city``/``county``/``msa``/``state``/``country``).
        value: Latest typical home value, dollars.
        period: The month that value is for (``YYYY-MM``).
    """

    name: str
    state: str
    county_name: str
    county_fips: str
    kind: str
    value: float
    period: str


@dataclass
class Build:
    """The rows one import writes, plus its report.

    Attributes:
        regions: ``(region_id, kind, name, parent_id, metro_id)`` rows.
        stats: ``(region_id, metric, source, value, period)`` rows.
        town_regions: ``(GeoNames id, region_id)`` rows.
        sources: The ``region_stats`` sources this build covers — the ones
            a write replaces.
        report: Counters for the run summary.
    """

    regions: list[tuple[str, str, str, str | None, str | None]] = field(default_factory=list)
    stats: list[tuple[str, str, str, float, str]] = field(default_factory=list)
    town_regions: list[tuple[str, str]] = field(default_factory=list)
    sources: set[str] = field(default_factory=lambda: {SOURCE_ACS, SOURCE_ZILLOW})
    report: Counter[str] = field(default_factory=Counter)


class SanityFloorError(RuntimeError):
    """The incoming town links are implausibly few next to the existing ones."""


def norm_name(name: str) -> str:
    """Normalise a place name for matching.

    Lower-cases, folds the saint/mount/fort abbreviations, turns hyphens and
    slashes into spaces and drops other punctuation.

    Args:
        name: A raw place name.

    Returns:
        The comparison key.
    """
    text = name.lower().replace('-', ' ').replace('/', ' ')
    text = re.sub(r'\bsaint\b|\bst\.?(?=\s)', 'st', text)
    text = re.sub(r'\bmount\b|\bmt\.?(?=\s)', 'mt', text)
    text = re.sub(r'\bfort\b|\bft\.?(?=\s)', 'ft', text)
    text = re.sub(r'[^a-z0-9 ]', '', text)
    return re.sub(r'\s+', ' ', text).strip()


def split_place_name(name: str) -> tuple[str, str | None]:
    """Strip a Gazetteer place name's suffix and find its short form.

    ``'Leadville city'`` → ``('Leadville', None)``. A consolidated government
    also yields the leading component people call the place by:
    ``'Nashville-Davidson metropolitan government (balance)'`` →
    ``('Nashville-Davidson', 'Nashville')``.

    Args:
        name: The Gazetteer ``NAME`` value.

    Returns:
        The base name, and the short form for a consolidated government or
        ``(balance)`` place (None otherwise).
    """
    base, n_balance = _BALANCE.subn('', name.strip())
    base, n_government = _GOVERNMENT.subn('', base)
    base = _LSAD.sub('', base)
    if not (n_balance or n_government):
        return base, None
    short = re.split(r'[-/,]', base, maxsplit=1)[0].strip()
    return base, short if short and short != base else None


def _zip_text(path: Path) -> Iterator[str]:
    """Yield the lines of a zip's first member (or of a plain text file).

    Args:
        path: A ``.zip`` holding one text member, or the text file itself.

    Yields:
        Decoded lines.
    """
    if path.suffix.lower() == '.zip':
        with zipfile.ZipFile(path) as zf, zf.open(zf.namelist()[0]) as raw:
            yield from io.TextIOWrapper(raw, encoding='utf-8', errors='replace')
    else:
        with open(path, encoding='utf-8', errors='replace') as fh:
            yield from fh


def _gazetteer_rows(path: Path) -> Iterator[dict[str, str]]:
    """Yield a Gazetteer file's rows keyed by its (space-padded) header.

    Args:
        path: A Gazetteer zip or tab-separated text file.

    Yields:
        One stripped ``column → value`` dict per row.
    """
    reader = csv.reader(_zip_text(path), delimiter='\t')
    header = [h.strip() for h in next(reader, [])]
    for row in reader:
        yield dict(zip(header, (c.strip() for c in row), strict=False))


def read_gazetteer_places(
    path: Path,
) -> tuple[dict[tuple[str, str], list[CensusPlace]], dict[str, str]]:
    """Read the Gazetteer place file into a match index.

    Args:
        path: ``<year>_Gaz_place_national.zip`` (or its text member).

    Returns:
        ``(state, normalised name) → places`` — a consolidated government is
        indexed under its short form too — and ``USPS → state FIPS``.
    """
    index: dict[tuple[str, str], list[CensusPlace]] = defaultdict(list)
    state_fips: dict[str, str] = {}
    for rec in _gazetteer_rows(path):
        try:
            lat, lon = float(rec['INTPTLAT']), float(rec['INTPTLONG'])
            area_m2 = float(rec['ALAND']) + float(rec['AWATER'])
        except (KeyError, ValueError):
            continue
        base, short = split_place_name(rec['NAME'])
        place = CensusPlace(
            geoid=rec['GEOID'],
            name=short or base,
            state=rec['USPS'],
            lat=lat,
            lon=lon,
            radius_km=math.sqrt(area_m2 / math.pi) / 1000.0,
        )
        state_fips[place.state] = place.geoid[:2]
        for key in {norm_name(base), norm_name(short) if short else ''} - {''}:
            index[(place.state, key)].append(place)
    return dict(index), state_fips


def read_gazetteer_counties(path: Path) -> dict[str, str]:
    """Read the Gazetteer county file.

    Args:
        path: ``<year>_Gaz_counties_national.zip`` (or its text member).

    Returns:
        Five-digit county FIPS → county name ("Lake County").
    """
    return {rec['GEOID']: rec['NAME'] for rec in _gazetteer_rows(path) if rec.get('GEOID')}


def read_gazetteer_cousubs(path: Path) -> dict[tuple[str, str], list[CensusPlace]]:
    """Read the Gazetteer county-subdivision file into a match index.

    Only subdivisions that are working governments (``FUNCSTAT`` ``A`` — the
    townships and towns of the Northeast and Midwest) are kept; elsewhere
    they are statistical areas nobody calls home.

    Args:
        path: ``<year>_Gaz_cousubs_national.zip`` (or its text member).

    Returns:
        ``(state, normalised name)`` → subdivisions, named without their
        "township"/"town" suffix.
    """
    index: dict[tuple[str, str], list[CensusPlace]] = defaultdict(list)
    for rec in _gazetteer_rows(path):
        if rec.get('FUNCSTAT') != 'A':
            continue
        try:
            lat, lon = float(rec['INTPTLAT']), float(rec['INTPTLONG'])
            area_m2 = float(rec['ALAND']) + float(rec['AWATER'])
        except (KeyError, ValueError):
            continue
        name = _COUSUB_LSAD.sub('', rec['NAME'])
        index[(rec['USPS'], norm_name(name))].append(
            CensusPlace(
                geoid=rec['GEOID'],
                name=name,
                state=rec['USPS'],
                lat=lat,
                lon=lon,
                radius_km=math.sqrt(area_m2 / math.pi) / 1000.0,
            )
        )
    return dict(index)


def acs_period(path: Path) -> str:
    """Derive an ACS 5-year table's span from its file name.

    Args:
        path: e.g. ``acsdt5y2024-b19013.dat``.

    Returns:
        ``'2020-2024'``, or ``'5-year'`` when the name carries no year.
    """
    found = _ACS_YEAR.search(path.name)
    if not found:
        return '5-year'
    end = int(found.group(1))
    return f'{end - 4}-{end}'


def read_acs_table(path: Path) -> dict[str, float]:
    """Read one ACS table-based summary file's first estimate per region.

    Keeps the nation, state, county, county-subdivision, place and
    metro/micropolitan rows.
    Non-positive estimates are the Census's "no value" codes and are dropped.

    Args:
        path: A pipe-delimited ``GEO_ID|<estimate>|<margin>…`` file.

    Returns:
        ``region_id`` → estimate.
    """
    kinds = ('us', 'state', 'county', 'cousub', 'place', 'metro')
    values: dict[str, float] = {}
    with open(path, encoding='utf-8', errors='replace') as fh:
        next(fh, None)
        for line in fh:
            geo, _, rest = line.partition('|')
            found = _ACS_GEO.match(geo)
            if not found:
                continue
            try:
                estimate = float(rest.split('|', 1)[0])
            except ValueError:
                continue
            if estimate <= 0:
                continue
            kind, code = next((k, c) for k, c in zip(kinds, found.groups(), strict=True) if c)
            values[region_id(kind, code)] = estimate
    return values


def read_xlsx_rows(path: Path) -> list[list[str]]:
    """Read an xlsx workbook's first sheet as rows of strings.

    A minimal standard-library reader (shared strings, inline strings and
    plain values) — enough for the Census delineation file, with no
    spreadsheet dependency.

    Args:
        path: The ``.xlsx`` file.

    Returns:
        Rows of cell text; missing cells are ''.
    """
    with zipfile.ZipFile(path) as zf:
        shared: list[str] = []
        if 'xl/sharedStrings.xml' in zf.namelist():
            root = ElementTree.fromstring(zf.read('xl/sharedStrings.xml'))
            shared = [
                ''.join(t.text or '' for t in si.iter(f'{_XLSX_NS}t'))
                for si in root.findall(f'{_XLSX_NS}si')
            ]
        sheet = ElementTree.fromstring(zf.read('xl/worksheets/sheet1.xml'))
    rows: list[list[str]] = []
    for row in sheet.iter(f'{_XLSX_NS}row'):
        cells: dict[int, str] = {}
        for cell in row.findall(f'{_XLSX_NS}c'):
            letters = re.match(r'[A-Z]+', cell.get('r', 'A'))
            column = 0
            for letter in letters.group() if letters else 'A':
                column = column * 26 + ord(letter) - 64
            if cell.get('t') == 'inlineStr':
                text = ''.join(t.text or '' for t in cell.iter(f'{_XLSX_NS}t'))
            else:
                value = cell.find(f'{_XLSX_NS}v')
                text = value.text if value is not None and value.text else ''
                if cell.get('t') == 's' and text:
                    text = shared[int(text)]
            cells[column - 1] = text.strip()
        rows.append([cells.get(i, '') for i in range(max(cells, default=-1) + 1)])
    return rows


def read_cbsa(path: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Read the Census CBSA delineation file.

    Args:
        path: ``list1_<year>.xlsx``.

    Returns:
        CBSA code → title, and five-digit county FIPS → CBSA code.

    Raises:
        ValueError: When the sheet has no ``CBSA Code`` header row.
    """
    rows = read_xlsx_rows(path)
    start = next((i for i, r in enumerate(rows) if r and r[0] == 'CBSA Code'), None)
    if start is None:
        raise ValueError(f'{path}: no "CBSA Code" header row')
    header = rows[start]
    titles: dict[str, str] = {}
    counties: dict[str, str] = {}
    for row in rows[start + 1 :]:
        rec = dict(zip(header, row, strict=False))
        code = rec.get('CBSA Code', '')
        state, county = rec.get('FIPS State Code', ''), rec.get('FIPS County Code', '')
        if not (code.isdigit() and state.isdigit() and county.isdigit()):
            continue
        titles[code] = rec.get('CBSA Title', code)
        counties[state.zfill(2) + county.zfill(3)] = code
    return titles, counties


def read_zillow(path: Path) -> list[ZillowRow]:
    """Read a Zillow ZHVI CSV, keeping each region's latest value.

    The files carry one column per month since 2000; a region whose newest
    value is more than :data:`ZILLOW_MAX_LAG_MONTHS` columns back is stale
    and skipped.

    Args:
        path: A city / county / metro / state ZHVI CSV.

    Returns:
        One row per region with a current value.
    """
    rows: list[ZillowRow] = []
    with open(path, encoding='utf-8', newline='') as fh:
        reader = csv.reader(fh)
        header = next(reader, [])
        months = [i for i, h in enumerate(header) if re.fullmatch(r'\d{4}-\d{2}-\d{2}', h)]
        recent = months[-ZILLOW_MAX_LAG_MONTHS:][::-1]
        for raw in reader:
            rec = dict(zip(header, raw, strict=False))
            latest = next((i for i in recent if i < len(raw) and raw[i].strip()), None)
            if latest is None:
                continue
            try:
                value = float(raw[latest])
            except ValueError:
                continue
            state_fips = rec.get('StateCodeFIPS', '').strip()
            county_code = rec.get('MunicipalCodeFIPS', '').strip()
            rows.append(
                ZillowRow(
                    name=rec.get('RegionName', '').strip(),
                    state=(rec.get('State') or rec.get('StateName') or '').strip(),
                    county_name=rec.get('CountyName', '').strip(),
                    county_fips=(
                        state_fips.zfill(2) + county_code.zfill(3)
                        if state_fips and county_code
                        else ''
                    ),
                    kind=rec.get('RegionType', '').strip(),
                    value=value,
                    period=header[latest][:7],
                )
            )
    return rows


def read_towns(conn: sqlite3.Connection) -> list[Town]:
    """Read the US GeoNames settlements from the sidecar.

    Args:
        conn: An open connection with the sidecar attached.

    Returns:
        The US towns that carry a state code; rows from before the importer
        stored ``admin1Code`` are left out.
    """
    towns: list[Town] = []
    rows = conn.execute(
        'SELECT source_id, name, lat, lon, population, details FROM places_db.places '
        "WHERE source = 'geonames'"
    )
    for row in rows:
        try:
            details = json.loads(row['details'])
        except ValueError:
            continue
        if details.get('country') != 'US' or not details.get('admin1Code'):
            continue
        if row['lat'] is None or row['lon'] is None:
            continue
        county = str(details.get('admin2Code') or '')
        towns.append(
            Town(
                source_id=row['source_id'],
                name=row['name'],
                state=str(details['admin1Code']),
                state_name=str(details.get('region') or details['admin1Code']),
                county=county.zfill(3) if county.isdigit() else '',
                lat=row['lat'],
                lon=row['lon'],
                population=row['population'] or 0,
            )
        )
    return towns


def county_key(name: str) -> str:
    """Normalise a county name for matching, without its "County"/"Parish" word.

    Args:
        name: ``'Lake County'``, ``'LAKE'``, ``'Orleans Parish'`` …

    Returns:
        The comparison key (``'lake'``, ``'orleans'``).
    """
    return _COUNTY_WORD.sub('', norm_name(name))


def lodging_metric(month: int) -> str:
    """The region metric holding one calendar month's lodging per diem.

    Args:
        month: 1–12.

    Returns:
        ``'lodging_m01'`` … ``'lodging_m12'``.
    """
    return f'lodging_m{month:02d}'


def perdiem_targets(
    rate: Mapping[str, Any],
    state: str,
    county_fips: Mapping[tuple[str, str], str],
    towns: Mapping[tuple[str, str], Sequence[Town]],
    town_regions: Mapping[str, str],
) -> list[str]:
    """The regions one GSA rate area covers.

    The table's ``County`` column is usually a ``/``-separated county list,
    but a few dozen rows are prose ("City limits of Sedona", "Dauphin
    excluding Hershey", the Washington DC area's sentence). In order: the
    listed counties; else, when the text does not single out a city, any
    county of the state it names; else the towns in the ``City`` column, at
    town level. Washington DC is its one county.

    Args:
        rate: One table row.
        state: The row's state FIPS ('' = unknown).
        county_fips: (state FIPS, :func:`county_key`) → county FIPS.
        towns: Towns keyed by (USPS, normalised name).
        town_regions: Town ``source_id`` → starting region id.

    Returns:
        Region ids; empty when nothing matches.
    """
    text = str(rate.get('County') or '')
    listed = [
        region_id('county', county_fips[key])
        for part in text.split('/')
        if (key := (state, county_key(part))) in county_fips
    ]
    if listed:
        return listed
    if rate.get('State') == 'DC' and (state, 'district of columbia') in county_fips:
        return [region_id('county', county_fips[(state, 'district of columbia')])]
    words = f' {norm_name(text)} '
    if text and ' city ' not in words:
        named = [
            region_id('county', fips)
            for (st, key), fips in sorted(county_fips.items())
            if st == state and f' {key} ' in words
        ]
        if named:
            return named
    found: list[str] = []
    for city in str(rate.get('City') or '').split('/'):
        candidates = [
            t
            for t in towns.get((str(rate.get('State') or ''), norm_name(city)), ())
            if town_regions.get(t.source_id, '').startswith(('place:', 'cousub:'))
        ]
        if candidates:
            found.append(town_regions[max(candidates, key=lambda t: t.population).source_id])
    return found


def perdiem_stats(
    document: Mapping[str, Any],
    state_fips: Mapping[str, str],
    counties: Mapping[str, str],
    towns: Sequence[Town],
    town_regions: Mapping[str, str],
    report: Counter[str],
) -> list[tuple[str, str, str, float, str]]:
    """Turn the GSA lodging table into monthly stat rows per region.

    Each rate area's regions (:func:`perdiem_targets` — its counties, or a
    town when the area is one city) get its twelve monthly rates; the
    ``Standard Rate`` row — everywhere not in an area — goes on the national
    region, where a read for an unlisted county ends up.

    Args:
        document: ``{'fiscal_year', 'rates'}`` as the updater stages it.
        state_fips: USPS → state FIPS.
        counties: County FIPS → name.
        towns: The US settlements.
        town_regions: Town ``source_id`` → starting region id.
        report: Run counters (updated in place).

    Returns:
        ``(region_id, metric, source, value, period)`` rows.
    """
    period = f'FY{document.get("fiscal_year")}'
    county_fips = {(fips[:2], county_key(name)): fips for fips, name in counties.items()}
    by_name: dict[tuple[str, str], list[Town]] = defaultdict(list)
    for town in towns:
        by_name[(town.state, norm_name(town.name))].append(town)
    rows: dict[tuple[str, str], tuple[str, str, str, float, str]] = {}
    standard_done = False
    for rate in document.get('rates') or ():
        try:
            monthly = [float(rate[month]) for month in MONTHS]
        except (KeyError, TypeError, ValueError):
            continue
        if (rate.get('City') or '').strip().lower() == 'standard rate':
            targets = [] if standard_done else [US_REGION_ID]
            standard_done = True
        else:
            state = state_fips.get(rate.get('State') or '', '')
            targets = perdiem_targets(rate, state, county_fips, by_name, town_regions)
            report['per diem areas' if targets else 'per diem areas unplaced'] += 1
        for target in targets:
            for month, value in enumerate(monthly, start=1):
                metric = lodging_metric(month)
                rows[(target, metric)] = (target, metric, SOURCE_GSA, value, period)
    return list(rows.values())


def college_stats(
    schools: Sequence[Mapping[str, Any]],
    towns: Sequence[Town],
    town_regions: Mapping[str, str],
    report: Counter[str],
) -> list[tuple[str, str, str, float, str]]:
    """Pool college enrolment onto the towns the colleges are in.

    A school belongs to the town its mailing city names, when that town is
    within :data:`COLLEGE_MATCH_KM` of the school's coordinates and has a
    region of its own (a place or township — a county-wide student count
    says nothing about one town). A mailing city that is only the campus —
    fewer residents than students (Penn State's "University Park") — or
    that matches no town hands the school to the most populous town within
    :data:`COLLEGE_NEIGHBOUR_KM` instead (State College). Online-only
    schools are left out; a mostly online school with a campus (the
    enrolment is not split) still counts in full, which overstates a few
    towns.

    Args:
        schools: Scorecard records (flat ``'school.city'``-style keys).
        towns: The US settlements.
        town_regions: Town ``source_id`` → starting region id.
        report: Run counters (updated in place).

    Returns:
        ``(region_id, 'students', source, enrolment, period)`` rows.
    """
    own = [t for t in towns if town_regions.get(t.source_id, '').startswith(('place:', 'cousub:'))]
    by_name: dict[tuple[str, str], list[Town]] = defaultdict(list)
    by_state: dict[str, list[Town]] = defaultdict(list)
    for town in own:
        by_name[(town.state, norm_name(town.name))].append(town)
        by_state[town.state].append(town)
    pooled: Counter[str] = Counter()
    for school in schools:
        students = (school.get('latest.student.size') or 0) + (
            school.get('latest.student.grad_students') or 0
        )
        lat, lon = school.get('location.lat'), school.get('location.lon')
        if students <= 0 or lat is None or lon is None or school.get('school.online_only') == 1:
            continue
        state = school.get('school.state') or ''
        named = [
            (haversine_m(lat, lon, t.lat, t.lon), t)
            for t in by_name.get((state, norm_name(school.get('school.city') or '')), ())
        ]
        distance_m, home = min(named, key=lambda pair: pair[0], default=(math.inf, None))
        if home is None or distance_m > COLLEGE_MATCH_KM * 1000.0 or home.population < students:
            neighbours = [
                t
                for t in by_state.get(state, ())
                if haversine_m(lat, lon, t.lat, t.lon) <= COLLEGE_NEIGHBOUR_KM * 1000.0
            ]
            home = max(neighbours, key=lambda t: t.population, default=home)
            if home is None or (not neighbours and distance_m > COLLEGE_MATCH_KM * 1000.0):
                report['colleges without a town'] += 1
                continue
        report['colleges placed'] += 1
        pooled[town_regions[home.source_id]] += students
    return [
        (rid, METRIC_STUDENTS, SOURCE_SCORECARD, float(n), 'latest')
        for rid, n in sorted(pooled.items())
    ]


def match_place(
    town: Town, index: Mapping[tuple[str, str], Sequence[CensusPlace]]
) -> CensusPlace | None:
    """Find the Census place a GeoNames town is.

    Candidates share the town's state and normalised name (or its
    :data:`PLACE_ALIASES` entry); the nearest wins if it lies inside a cut
    scaled to its own size. A large town whose name is unique in the state
    gets the wider :data:`MATCH_UNIQUE_KM` cut.

    Args:
        town: The settlement.
        index: The :func:`read_gazetteer_places` index.

    Returns:
        The matched place, or None.
    """
    key = norm_name(town.name)
    candidates = index.get((town.state, PLACE_ALIASES.get((town.state, key), key)), ())
    if not candidates:
        return None
    distance_km, best = min(
        ((haversine_m(town.lat, town.lon, c.lat, c.lon) / 1000.0, c) for c in candidates),
        key=lambda pair: pair[0],
    )
    cut = max(MATCH_MIN_KM, MATCH_RADIUS_FACTOR * best.radius_km + MATCH_MARGIN_KM)
    if len(candidates) == 1 and town.population >= MATCH_UNIQUE_MIN_POPULATION:
        cut = max(cut, MATCH_UNIQUE_KM)
    return best if distance_km <= cut else None


def match_cousub(
    town: Town, county_fips: str, index: Mapping[tuple[str, str], Sequence[CensusPlace]]
) -> CensusPlace | None:
    """Find the county subdivision a town that is no Census place is.

    Township names repeat across a state (every other Ohio county has a
    Washington township), so only subdivisions of the town's own county are
    candidates; the nearest wins inside the same size-scaled cut as
    :func:`match_place`.

    Args:
        town: The settlement.
        county_fips: The town's five-digit county FIPS ('' = unknown, no match).
        index: The :func:`read_gazetteer_cousubs` index.

    Returns:
        The matched subdivision, or None.
    """
    if not county_fips:
        return None
    key = norm_name(_COUSUB_LSAD.sub('', town.name, count=1))
    candidates = [c for c in index.get((town.state, key), ()) if c.geoid.startswith(county_fips)]
    if not candidates:
        return None
    distance_km, best = min(
        ((haversine_m(town.lat, town.lon, c.lat, c.lon) / 1000.0, c) for c in candidates),
        key=lambda pair: pair[0],
    )
    cut = max(MATCH_MIN_KM, MATCH_RADIUS_FACTOR * best.radius_km + MATCH_MARGIN_KM)
    return best if distance_km <= cut else None


def match_zillow_city(
    town: Town,
    place: CensusPlace,
    county_name: str,
    cities: Mapping[tuple[str, str], Sequence[ZillowRow]],
) -> ZillowRow | None:
    """Find the Zillow city row for a matched town.

    Looks the town up by state + name (then by the Census place's name); when
    Zillow lists several same-named cities in the state, the one in the
    town's county wins, and an unresolved tie matches nothing.

    Args:
        town: The settlement.
        place: Its matched Census place.
        county_name: The town's county name ('' when unknown).
        cities: Zillow city rows keyed by (state, normalised name).

    Returns:
        The Zillow row, or None.
    """
    rows = cities.get((town.state, norm_name(town.name))) or cities.get(
        (town.state, norm_name(place.name)), ()
    )
    if len(rows) <= 1:
        return rows[0] if rows else None
    wanted = norm_name(county_name)
    in_county = [r for r in rows if wanted and norm_name(r.county_name) == wanted]
    return in_county[0] if len(in_county) == 1 else None


def match_zillow_metros(
    titles: Mapping[str, str], metros: Iterable[ZillowRow]
) -> dict[str, ZillowRow]:
    """Pair Zillow metro rows with Census CBSA codes.

    Zillow names a metro by its lead city and state (``'Denver, CO'``); the
    Census title lists every principal city (``'Denver-Aurora-Centennial,
    CO'``). A Zillow row matches the CBSA in the same lead state whose city
    list starts with its name; the longest such name wins.

    Args:
        titles: CBSA code → Census title.
        metros: Zillow rows of kind ``msa``.

    Returns:
        CBSA code → Zillow row.
    """
    by_state: dict[str, list[tuple[str, ZillowRow]]] = defaultdict(list)
    for row in metros:
        city, _, state = row.name.rpartition(', ')
        if city and state:
            by_state[state].append((norm_name(city), row))
    matched: dict[str, ZillowRow] = {}
    for code, title in titles.items():
        cities, _, states = title.rpartition(', ')
        lead = norm_name(cities)
        fits = [
            (key, row)
            for key, row in by_state.get(states.split('-')[0], ())
            if lead == key or lead.startswith(key + ' ')
        ]
        if fits:
            matched[code] = max(fits, key=lambda pair: len(pair[0]))[1]
    return matched


def population_band(population: int) -> str:
    """Label a town's size for the run report.

    Args:
        population: Resident count.

    Returns:
        One of ``'<1k'``, ``'1k-10k'``, ``'10k-100k'``, ``'100k+'``.
    """
    if population < 1_000:
        return '<1k'
    if population < 10_000:
        return '1k-10k'
    if population < 100_000:
        return '10k-100k'
    return '100k+'


def build(
    towns: Sequence[Town],
    places: Mapping[tuple[str, str], Sequence[CensusPlace]],
    cousubs: Mapping[tuple[str, str], Sequence[CensusPlace]],
    state_fips: Mapping[str, str],
    counties: Mapping[str, str],
    cbsa_titles: Mapping[str, str],
    county_cbsa: Mapping[str, str],
    acs: Mapping[str, tuple[Mapping[str, float], str]],
    zillow: Mapping[str, Sequence[ZillowRow]],
    perdiem: Mapping[str, Any] | None = None,
    colleges: Sequence[Mapping[str, Any]] | None = None,
) -> Build:
    """Join the sources into region, stat and town-link rows.

    Regions: the nation, every state and county, every metro/micropolitan
    area, and each Census place or county subdivision some town matched. A
    county's parent is its state (or the place it is a borough of,
    :data:`PLACE_OVER_COUNTIES`); a place's parent is the county of its most
    populous matched town; a subdivision's is its own county.

    Args:
        towns: The US settlements.
        places: The Gazetteer place index.
        cousubs: The Gazetteer county-subdivision index.
        state_fips: USPS → state FIPS.
        counties: County FIPS → name.
        cbsa_titles: CBSA code → title.
        county_cbsa: County FIPS → CBSA code.
        acs: Metric → (``region_id`` → estimate, period) from the ACS tables.
        zillow: Zillow rows by file (``city``/``county``/``metro``/``state``).
        perdiem: The staged GSA lodging table, or None to leave its rows alone.
        colleges: The staged Scorecard schools, or None to leave theirs alone.

    Returns:
        The rows to write and the run report.
    """
    out = Build()
    state_names = {t.state: t.state_name for t in towns}
    borough_place = {c: place for place, cs in PLACE_OVER_COUNTIES.items() for c in cs}

    def metro_of(county_fips: str) -> str | None:
        """Region id of a county's metro, or None."""
        code = county_cbsa.get(county_fips)
        return region_id('metro', code) if code else None

    out.regions.append((US_REGION_ID, 'us', 'United States', None, None))
    for usps, fips in sorted(state_fips.items()):
        out.regions.append(
            (region_id('state', fips), 'state', state_names.get(usps, usps), US_REGION_ID, None)
        )
    for code, title in sorted(cbsa_titles.items()):
        out.regions.append((region_id('metro', code), 'metro', title, US_REGION_ID, None))
    for fips, name in sorted(counties.items()):
        over = borough_place.get(fips)
        parent = region_id('place', over) if over else region_id('state', fips[:2])
        out.regions.append((region_id('county', fips), 'county', name, parent, metro_of(fips)))

    zillow_cities: dict[tuple[str, str], list[ZillowRow]] = defaultdict(list)
    for row in zillow.get('city', ()):
        zillow_cities[(row.state, norm_name(row.name))].append(row)

    place_town: dict[str, tuple[CensusPlace, Town]] = {}
    sub_town: dict[str, CensusPlace] = {}
    for town in sorted(towns, key=lambda t: -t.population):
        band = population_band(town.population)
        out.report[f'towns {band}'] += 1
        town_state = state_fips.get(town.state)
        county_fips = f'{town_state}{town.county}' if town_state and town.county else ''
        place = match_place(town, places)
        if place is not None:
            out.report[f'matched {band}'] += 1
            rid = region_id('place', place.geoid)
            out.town_regions.append((town.source_id, rid))
            if place.geoid not in place_town:
                place_town[place.geoid] = (place, town)
                city = match_zillow_city(town, place, counties.get(county_fips, ''), zillow_cities)
                if city is not None:
                    out.stats.append(
                        (rid, METRIC_HOME_VALUE, SOURCE_ZILLOW, city.value, city.period)
                    )
                    out.report['zillow cities'] += 1
        elif (sub := match_cousub(town, county_fips, cousubs)) is not None:
            out.report[f'cousub start {band}'] += 1
            rid = region_id('cousub', sub.geoid)
            out.town_regions.append((town.source_id, rid))
            if sub.geoid not in sub_town:
                sub_town[sub.geoid] = sub
                city = match_zillow_city(town, sub, counties.get(county_fips, ''), zillow_cities)
                if city is not None:
                    out.stats.append(
                        (rid, METRIC_HOME_VALUE, SOURCE_ZILLOW, city.value, city.period)
                    )
                    out.report['zillow cities'] += 1
        elif county_fips in counties:
            out.report[f'county start {band}'] += 1
            out.town_regions.append((town.source_id, region_id('county', county_fips)))
        elif town_state:
            out.report[f'state start {band}'] += 1
            out.town_regions.append((town.source_id, region_id('state', town_state)))

    for geoid, (place, town) in sorted(place_town.items()):
        county_fips = f'{geoid[:2]}{town.county}' if town.county else ''
        boroughs = PLACE_OVER_COUNTIES.get(geoid)
        if boroughs or county_fips not in counties:
            parent = region_id('state', geoid[:2])
            metro = next((m for c in boroughs or () if (m := metro_of(c))), None)
        else:
            parent, metro = region_id('county', county_fips), None
        out.regions.append((region_id('place', geoid), 'place', place.name, parent, metro))
    for geoid, sub in sorted(sub_town.items()):
        county = geoid[:5]
        parent = (
            region_id('county', county) if county in counties else region_id('state', geoid[:2])
        )
        out.regions.append((region_id('cousub', geoid), 'cousub', sub.name, parent, None))

    known = {row[0] for row in out.regions}
    for metric, (values, period) in acs.items():
        for rid, value in values.items():
            if rid in known:
                out.stats.append((rid, metric, SOURCE_ACS, value, period))
    for row in zillow.get('county', ()):
        rid = region_id('county', row.county_fips) if row.county_fips else ''
        if rid in known:
            out.stats.append((rid, METRIC_HOME_VALUE, SOURCE_ZILLOW, row.value, row.period))
    metro_rows = [r for r in zillow.get('metro', ()) if r.kind == 'msa']
    for code, row in match_zillow_metros(cbsa_titles, metro_rows).items():
        out.stats.append(
            (region_id('metro', code), METRIC_HOME_VALUE, SOURCE_ZILLOW, row.value, row.period)
        )
        out.report['zillow metros'] += 1
    for row in zillow.get('metro', ()):
        if row.kind == 'country':
            out.stats.append(
                (US_REGION_ID, METRIC_HOME_VALUE, SOURCE_ZILLOW, row.value, row.period)
            )
    state_by_name = {
        name: state_fips[usps] for usps, name in state_names.items() if usps in state_fips
    }
    for row in zillow.get('state', ()):
        state_code = state_by_name.get(row.name)
        if state_code:
            out.stats.append(
                (
                    region_id('state', state_code),
                    METRIC_HOME_VALUE,
                    SOURCE_ZILLOW,
                    row.value,
                    row.period,
                )
            )
    if perdiem is not None:
        out.sources.add(SOURCE_GSA)
        out.stats.extend(
            perdiem_stats(perdiem, state_fips, counties, towns, dict(out.town_regions), out.report)
        )
    if colleges is not None:
        out.sources.add(SOURCE_SCORECARD)
        out.stats.extend(college_stats(colleges, towns, dict(out.town_regions), out.report))
    return out


def empty_sources(
    places: Mapping[tuple[str, str], Sequence[CensusPlace]],
    cousubs: Mapping[tuple[str, str], Sequence[CensusPlace]],
    counties: Mapping[str, str],
    cbsa_titles: Mapping[str, str],
    acs: Mapping[str, tuple[Mapping[str, float], str]],
    zillow: Mapping[str, Sequence[ZillowRow]],
) -> list[str]:
    """Name the sources that parsed to nothing.

    A download that saved an error page instead of the file parses to an
    empty table; writing that would silently drop a whole metric.

    Args:
        places: The Gazetteer place index.
        cousubs: The Gazetteer county-subdivision index.
        counties: County FIPS → name.
        cbsa_titles: CBSA code → title.
        acs: Metric → (values, period) from the ACS tables.
        zillow: Zillow rows by file.

    Returns:
        Labels of the empty sources (an ACS table counts as empty without
        its national row); an empty list when all are usable.
    """
    problems = [
        label
        for label, rows in (
            ('Gazetteer places', places),
            ('Gazetteer county subdivisions', cousubs),
            ('Gazetteer counties', counties),
            ('CBSA delineation', cbsa_titles),
        )
        if not rows
    ]
    problems += [f'ACS {m}' for m, (values, _) in acs.items() if US_REGION_ID not in values]
    problems += [f'Zillow {kind}' for kind, rows in zillow.items() if not rows]
    return problems


def check_sanity_floor(conn: sqlite3.Connection, incoming: int) -> None:
    """Guard the full replace against a gutted run.

    A truncated download or an un-migrated GeoNames slice must not silently
    wipe healthy town links.

    Args:
        conn: An open connection with the sidecar attached.
        incoming: Town links the run would write.

    Raises:
        SanityFloorError: When ``incoming`` is under :data:`SANITY_FLOOR` of
            the existing count (``--force`` skips the check).
    """
    existing = conn.execute('SELECT count(*) FROM places_db.town_regions').fetchone()[0]
    if existing >= SANITY_MIN_ROWS and incoming < existing * SANITY_FLOOR:
        raise SanityFloorError(
            f'Sanity floor: {incoming:,} town links would replace {existing:,}; '
            'refusing. --force overrides.'
        )


def write(conn: sqlite3.Connection, built: Build, force: bool = False) -> None:
    """Replace the region tier with one build, in a single sidecar transaction.

    Only the ``region_stats`` sources this build covers are replaced — rows
    from other importers (the FBI crime rates) stay, and so do the per-diem
    and college rows when their file was not given.

    Args:
        conn: An open, initialised connection with the sidecar attached.
        built: The rows to write.
        force: Skip the sanity floor.

    Raises:
        SanityFloorError: See :func:`check_sanity_floor`.
    """
    if not force:
        check_sanity_floor(conn, len(built.town_regions))
    synced_at = now_canonical()
    with conn:
        conn.execute('DELETE FROM places_db.regions')
        conn.executemany(
            'DELETE FROM places_db.region_stats WHERE source = ?',
            [(source,) for source in sorted(built.sources)],
        )
        conn.execute('DELETE FROM places_db.town_regions')
        conn.executemany(
            'INSERT INTO places_db.regions (region_id, kind, name, parent_id, metro_id) '
            'VALUES (?, ?, ?, ?, ?)',
            built.regions,
        )
        conn.executemany(
            'INSERT OR REPLACE INTO places_db.region_stats '
            '(region_id, metric, source, value, period, synced_at) VALUES (?, ?, ?, ?, ?, ?)',
            [(*row, synced_at) for row in built.stats],
        )
        conn.executemany(
            'INSERT OR REPLACE INTO places_db.town_regions (source_id, region_id) VALUES (?, ?)',
            built.town_regions,
        )


def print_report(built: Build) -> None:
    """Print the run summary: match rates by town size and row counts.

    Args:
        built: The finished build.
    """
    report = built.report
    print('Town → Census place match by population:', flush=True)
    for band in ('<1k', '1k-10k', '10k-100k', '100k+'):
        total = report[f'towns {band}']
        if total:
            share = 100.0 * report[f'matched {band}'] / total
            print(
                f'  {band:9} {total:6,} towns · {share:5.1f}% a place · '
                f'{report[f"cousub start {band}"]:,} a township/town · '
                f'{report[f"county start {band}"]:,} start at county',
                flush=True,
            )
    by_metric = Counter((metric, source) for _, metric, source, _, _ in built.stats)
    stats = ' · '.join(f'{m}/{s} {n:,}' for (m, s), n in sorted(by_metric.items()))
    print(f'Regions {len(built.regions):,} · town links {len(built.town_regions):,}', flush=True)
    print(f'Stats: {stats}', flush=True)
    print(
        f'Zillow joins: {report["zillow cities"]:,} cities, {report["zillow metros"]:,} metros',
        flush=True,
    )
    if SOURCE_GSA in built.sources:
        print(
            f'Per diem: {report["per diem areas"]:,} rate areas placed, '
            f'{report["per diem areas unplaced"]:,} unplaced',
            flush=True,
        )
    if SOURCE_SCORECARD in built.sources:
        print(
            f'Colleges: {report["colleges placed"]:,} placed in a town, '
            f'{report["colleges without a town"]:,} not',
            flush=True,
        )


def run(args: argparse.Namespace) -> int:
    """Read the source files, build the tier, and (unless dry-run) write it.

    Args:
        args: Parsed arguments.

    Returns:
        A process exit code.
    """
    paths = {
        name: Path(getattr(args, name))
        for name in (
            'acs_income',
            'acs_home_value',
            'gaz_places',
            'gaz_cousubs',
            'gaz_counties',
            'cbsa',
            'zillow_city',
            'zillow_county',
            'zillow_metro',
            'zillow_state',
        )
    }
    missing = [str(p) for p in paths.values() if not p.exists()]
    if missing:
        print(f'Source file not found: {", ".join(missing)}', file=sys.stderr)
        return 1

    conn = get_connection()
    init_db(conn)
    towns = read_towns(conn)
    if not towns:
        print(
            'No US GeoNames towns with state/county codes in the sidecar — '
            're-run the GeoNames import first.',
            file=sys.stderr,
        )
        return 1
    print(f'Read {len(towns):,} US towns from the sidecar', flush=True)
    places, state_fips = read_gazetteer_places(paths['gaz_places'])
    cousubs = read_gazetteer_cousubs(paths['gaz_cousubs'])
    counties = read_gazetteer_counties(paths['gaz_counties'])
    cbsa_titles, county_cbsa = read_cbsa(paths['cbsa'])
    acs = {
        METRIC_INCOME: (read_acs_table(paths['acs_income']), acs_period(paths['acs_income'])),
        METRIC_HOME_VALUE: (
            read_acs_table(paths['acs_home_value']),
            acs_period(paths['acs_home_value']),
        ),
    }
    zillow = {
        kind: read_zillow(paths[f'zillow_{kind}']) for kind in ('city', 'county', 'metro', 'state')
    }
    perdiem = json.loads(Path(args.perdiem).read_text()) if args.perdiem else None
    colleges = json.loads(Path(args.colleges).read_text())['schools'] if args.colleges else None
    empty = empty_sources(places, cousubs, counties, cbsa_titles, acs, zillow)
    empty += ['GSA per diem'] if perdiem is not None and not perdiem.get('rates') else []
    empty += ['College Scorecard'] if colleges is not None and not colleges else []
    if empty:
        print(f'Source parsed to nothing: {", ".join(empty)} — not writing.', file=sys.stderr)
        return 1
    built = build(
        towns,
        places,
        cousubs,
        state_fips,
        counties,
        cbsa_titles,
        county_cbsa,
        acs,
        zillow,
        perdiem,
        colleges,
    )
    print_report(built)
    if args.dry_run:
        print('Dry run — not writing.', flush=True)
        return 0
    try:
        write(conn, built, force=args.force)
    except SanityFloorError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    import api.db

    print(f'Loaded into {api.db.places_db_path()}', flush=True)
    return 0


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse the command line.

    Args:
        argv: Argument list (defaults to ``sys.argv``).

    Returns:
        The parsed namespace.
    """
    parser = argparse.ArgumentParser(description=(__doc__ or '').split('\n', 1)[0])
    parser.add_argument('--acs-income', required=True, help='ACS B19013 .dat')
    parser.add_argument('--acs-home-value', required=True, help='ACS B25077 .dat')
    parser.add_argument('--gaz-places', required=True, help='Gazetteer place zip')
    parser.add_argument('--gaz-cousubs', required=True, help='Gazetteer county-subdivision zip')
    parser.add_argument('--gaz-counties', required=True, help='Gazetteer counties zip')
    parser.add_argument('--cbsa', required=True, help='Census CBSA delineation xlsx')
    parser.add_argument('--zillow-city', required=True, help='Zillow ZHVI city CSV')
    parser.add_argument('--zillow-county', required=True, help='Zillow ZHVI county CSV')
    parser.add_argument('--zillow-metro', required=True, help='Zillow ZHVI metro CSV')
    parser.add_argument('--zillow-state', required=True, help='Zillow ZHVI state CSV')
    parser.add_argument('--perdiem', help='Staged GSA lodging per-diem JSON (optional)')
    parser.add_argument('--colleges', help='Staged College Scorecard JSON (optional)')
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
