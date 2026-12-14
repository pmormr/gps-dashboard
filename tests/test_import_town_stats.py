"""Tests for the area-statistics importer (``tools/import_town_stats.py``).

Covers the pure pieces — name normalisation, the source-file readers, the
town → Census place / Zillow joins — and the build + full-replace write
against the isolated temp sidecar (the ``client`` fixture).
"""

from __future__ import annotations

import zipfile
from collections import Counter
from pathlib import Path

import pytest

from api.db import get_connection, region_chain
from tools.import_places import GEONAMES_KIND_RANKS, GEONAMES_SOURCE, Place, load
from tools.import_town_stats import (
    MATCH_UNIQUE_MIN_POPULATION,
    SANITY_MIN_ROWS,
    Build,
    CensusPlace,
    SanityFloorError,
    Town,
    ZillowRow,
    acs_period,
    build,
    college_stats,
    empty_sources,
    lodging_metric,
    match_cousub,
    match_place,
    match_zillow_city,
    match_zillow_metros,
    norm_name,
    perdiem_stats,
    read_acs_table,
    read_cbsa,
    read_gazetteer_counties,
    read_gazetteer_cousubs,
    read_gazetteer_places,
    read_towns,
    read_zillow,
    split_place_name,
    write,
)


def _town(
    name: str = 'Leadville',
    state: str = 'CO',
    county: str = '065',
    lat: float = 39.25,
    lon: float = -106.29,
    population: int = 2600,
    source_id: str = '1',
) -> Town:
    """Build a town with Leadville-shaped defaults."""
    return Town(source_id, name, state, 'Colorado', county, lat, lon, population)


def _place(
    geoid: str = '0844320',
    name: str = 'Leadville',
    state: str = 'CO',
    lat: float = 39.25,
    lon: float = -106.29,
    radius_km: float = 1.0,
) -> CensusPlace:
    """Build a Census place with Leadville-shaped defaults."""
    return CensusPlace(geoid, name, state, lat, lon, radius_km)


def _zillow(name: str, state: str = 'CO', county: str = '', value: float = 1.0) -> ZillowRow:
    """Build a Zillow city row."""
    return ZillowRow(name, state, county, '', 'city', value, '2026-10')


def _xlsx(path: Path, rows: list[list[str]]) -> Path:
    """Write a minimal one-sheet xlsx whose cells are all shared strings."""
    strings = sorted({cell for row in rows for cell in row})
    ns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    shared = ''.join(f'<si><t>{s}</t></si>' for s in strings)
    body = ''
    for r, row in enumerate(rows, start=1):
        cells = ''.join(
            f'<c r="{chr(65 + c)}{r}" t="s"><v>{strings.index(cell)}</v></c>'
            for c, cell in enumerate(row)
            if cell
        )
        body += f'<row r="{r}">{cells}</row>'
    with zipfile.ZipFile(path, 'w') as zf:
        zf.writestr('xl/sharedStrings.xml', f'<sst xmlns="{ns}">{shared}</sst>')
        zf.writestr(
            'xl/worksheets/sheet1.xml',
            f'<worksheet xmlns="{ns}"><sheetData>{body}</sheetData></worksheet>',
        )
    return path


# --- names ------------------------------------------------------------------------------


def test_norm_name_folds_abbreviations_and_punctuation():
    assert norm_name('St. Louis') == norm_name('Saint Louis') == 'st louis'
    assert norm_name('Mount Vernon') == norm_name('Mt. Vernon')
    assert norm_name('Winston-Salem') == 'winston salem'
    assert norm_name("Coeur d'Alene") == 'coeur dalene'
    assert norm_name('Louisville/Jefferson County') == 'louisville jefferson county'


def test_split_place_name_strips_the_suffix():
    assert split_place_name('Leadville city') == ('Leadville', None)
    assert split_place_name('Boise City city') == ('Boise City', None)
    assert split_place_name('Abanda CDP') == ('Abanda', None)


def test_split_place_name_short_form_for_consolidated_governments():
    assert split_place_name('Nashville-Davidson metropolitan government (balance)') == (
        'Nashville-Davidson',
        'Nashville',
    )
    assert split_place_name('Lexington-Fayette urban county') == ('Lexington-Fayette', 'Lexington')
    assert split_place_name('Louisville/Jefferson County metro government (balance)') == (
        'Louisville/Jefferson County',
        'Louisville',
    )
    # A plain hyphenated town keeps its whole name and gets no short form.
    assert split_place_name('Winston-Salem city') == ('Winston-Salem', None)
    # "(balance)" alone: the base is already the short name.
    assert split_place_name('Indianapolis city (balance)') == ('Indianapolis', None)


# --- readers ----------------------------------------------------------------------------


def test_read_gazetteer_places_indexes_base_and_short_names(tmp_path):
    path = tmp_path / 'places.txt'
    path.write_text(
        'USPS\tGEOID\tANSICODE\tNAME\tLSAD\tFUNCSTAT\tALAND\tAWATER\tALAND_SQMI\tAWATER_SQMI'
        '\tINTPTLAT\tINTPTLONG   \n'
        'CO\t0844320\t1\tLeadville city\t25\tA\t3141592\t0\t1\t0\t39.25\t-106.29   \n'
        'TN\t4752006\t2\tNashville-Davidson metropolitan government (balance)\t00\tA'
        '\t1231720706\t55955372\t1\t1\t36.17\t-86.78\n'
        'XX\t9900000\t3\tBroken city\t25\tA\tn/a\t0\t1\t0\t1\t1\n'
    )
    index, state_fips = read_gazetteer_places(path)
    assert state_fips == {'CO': '08', 'TN': '47'}
    (leadville,) = index[('CO', 'leadville')]
    assert leadville.geoid == '0844320' and leadville.radius_km == pytest.approx(1.0, abs=1e-3)
    assert index[('TN', 'nashville')] == index[('TN', 'nashville davidson')]
    assert index[('TN', 'nashville')][0].name == 'Nashville'


def test_read_gazetteer_counties_from_zip(tmp_path):
    path = tmp_path / 'counties.zip'
    with zipfile.ZipFile(path, 'w') as zf:
        zf.writestr('c.txt', 'USPS\tGEOID\tANSICODE\tNAME\nCO\t08065\t1\tLake County\n')
    assert read_gazetteer_counties(path) == {'08065': 'Lake County'}


def test_read_gazetteer_cousubs_keeps_working_governments(tmp_path):
    path = tmp_path / 'cousubs.txt'
    path.write_text(
        'USPS\tGEOID\tANSICODE\tNAME\tFUNCSTAT\tALAND\tAWATER\tALAND_SQMI\tAWATER_SQMI'
        '\tINTPTLAT\tINTPTLONG\n'
        'NJ\t3402320230\t1\tEdison township\tA\t78000000\t0\t30\t0\t40.50\t-74.35\n'
        'MI\t2616313120\t2\tCanton charter township\tA\t93000000\t0\t36\t0\t42.31\t-83.48\n'
        'CO\t0800190399\t3\tBrighton CCD\tS\t1\t0\t1\t0\t39.9\t-104.8\n'
    )
    index = read_gazetteer_cousubs(path)
    assert set(index) == {('NJ', 'edison'), ('MI', 'canton')}
    (edison,) = index[('NJ', 'edison')]
    assert (edison.geoid, edison.name) == ('3402320230', 'Edison')


def test_acs_period_from_file_name():
    assert acs_period(Path('acsdt5y2024-b19013.dat')) == '2020-2024'
    assert acs_period(Path('income.dat')) == '5-year'


def test_read_acs_table_keeps_the_region_kinds_and_drops_no_value_codes(tmp_path):
    path = tmp_path / 'acsdt5y2024-b19013.dat'
    path.write_text(
        'GEO_ID|B19013_E001|B19013_M001\n'
        '0100000US|80734|166\n'
        '0100089US|59300|550\n'
        '0400000US08|95470|500\n'
        '0500000US08065|96575|9000\n'
        '1600000US0844320|86350|12000\n'
        '0600000US3402320230|125145|6156\n'
        '1600000US0800001|-666666666|-222222222\n'
        '310M700US19740|105000|900\n'
        '1400000US08065961700|70000|8000\n'
    )
    assert read_acs_table(path) == {
        'us': 80734.0,
        'state:08': 95470.0,
        'county:08065': 96575.0,
        'place:0844320': 86350.0,
        'cousub:3402320230': 125145.0,
        'metro:19740': 105000.0,
    }


def test_read_cbsa_maps_counties_to_metros(tmp_path):
    path = _xlsx(
        tmp_path / 'list1.xlsx',
        [
            ['Table with a title row'],
            [
                'CBSA Code',
                'CBSA Title',
                'Metropolitan/Micropolitan Statistical Area',
                'FIPS State Code',
                'FIPS County Code',
            ],
            ['19740', 'Denver-Aurora-Centennial, CO', 'Metropolitan Statistical Area', '08', '031'],
            ['19740', 'Denver-Aurora-Centennial, CO', 'Metropolitan Statistical Area', '08', '001'],
            ['Note: a footnote row'],
        ],
    )
    titles, counties = read_cbsa(path)
    assert titles == {'19740': 'Denver-Aurora-Centennial, CO'}
    assert counties == {'08031': '19740', '08001': '19740'}


def test_read_cbsa_without_a_header_row_raises(tmp_path):
    with pytest.raises(ValueError):
        read_cbsa(_xlsx(tmp_path / 'bad.xlsx', [['nothing', 'useful']]))


def test_read_zillow_keeps_the_latest_month_and_skips_stale_series(tmp_path):
    path = tmp_path / 'city.csv'
    path.write_text(
        'RegionID,SizeRank,RegionName,RegionType,StateName,State,Metro,CountyName,'
        '2026-06-30,2026-07-31,2026-08-31,2026-09-30,2026-10-31\n'
        '1,0,Leadville,city,CO,CO,,Lake County,1,2,3,4,497932.5\n'
        '2,1,Lagging,city,CO,CO,,Lake County,1,2,3,400000,\n'
        '3,2,Stale,city,CO,CO,,Lake County,1,,,,\n'
    )
    rows = read_zillow(path)
    assert [(r.name, r.value, r.period) for r in rows] == [
        ('Leadville', 497932.5, '2026-10'),
        ('Lagging', 400000.0, '2026-09'),
    ]
    assert rows[0].state == 'CO' and rows[0].county_name == 'Lake County'


def test_read_zillow_county_rows_carry_the_fips(tmp_path):
    path = tmp_path / 'county.csv'
    path.write_text(
        'RegionID,SizeRank,RegionName,RegionType,StateName,State,Metro,StateCodeFIPS,'
        'MunicipalCodeFIPS,2026-10-31\n'
        '1,0,Lake County,county,CO,CO,,8,65,508652\n'
    )
    (row,) = read_zillow(path)
    assert row.county_fips == '08065' and row.kind == 'county'


# --- matching ---------------------------------------------------------------------------


def test_match_place_takes_the_nearest_same_named_place():
    near, far = _place(geoid='A'), _place(geoid='B', lat=40.5)
    assert match_place(_town(), {('CO', 'leadville'): [far, near]}) is near


def test_match_place_rejects_a_namesake_out_of_range():
    index = {('CO', 'leadville'): [_place(lat=40.5)]}
    assert match_place(_town(), index) is None
    assert match_place(_town(state='UT'), index) is None


def test_match_place_cut_grows_with_the_place():
    # ~16 km from the internal point: inside a sprawling city, outside a small one.
    town = _town(name='Los Angeles', state='CA', lat=34.05, lon=-118.24, population=3_800_000)
    sprawl = _place(name='Los Angeles', state='CA', lat=34.02, lon=-118.41, radius_km=20.0)
    small = _place(name='Los Angeles', state='CA', lat=34.02, lon=-118.41, radius_km=2.0)
    decoy = _place(geoid='X', name='Los Angeles', state='CA', lat=36.0, lon=-120.0)
    assert match_place(town, {('CA', 'los angeles'): [sprawl, decoy]}) is sprawl
    assert match_place(town, {('CA', 'los angeles'): [small, decoy]}) is None


def test_match_place_unique_name_reaches_further_for_a_large_town():
    # San Francisco's internal point sits ~54 km offshore.
    place = _place(name='San Francisco', state='CA', lat=37.727, lon=-123.032, radius_km=13.8)
    index = {('CA', 'san francisco'): [place]}
    city = _town(name='San Francisco', state='CA', lat=37.77, lon=-122.42, population=800_000)
    assert match_place(city, index) is place
    village = _town(
        name='San Francisco',
        state='CA',
        lat=37.77,
        lon=-122.42,
        population=MATCH_UNIQUE_MIN_POPULATION - 1,
    )
    assert match_place(village, index) is None


def test_match_place_uses_the_alias_table():
    place = _place(name='Boise City', state='ID', lat=43.6, lon=-116.2, radius_km=8.0)
    town = _town(name='Boise', state='ID', lat=43.61, lon=-116.2, population=235_000)
    assert match_place(town, {('ID', 'boise city'): [place]}) is place


def test_match_cousub_stays_inside_the_towns_county():
    here = CensusPlace('3402320230', 'Edison', 'NJ', 40.50, -74.35, 5.0)
    elsewhere = CensusPlace('3400120230', 'Edison', 'NJ', 40.51, -74.36, 5.0)
    index = {('NJ', 'edison'): [elsewhere, here]}
    town = Town('5', 'Edison', 'NJ', 'New Jersey', '023', 40.52, -74.41, 100_000)
    assert match_cousub(town, '34023', index) is here
    # "… Township" in the GeoNames name still matches.
    named = Town('6', 'Edison Township', 'NJ', 'New Jersey', '023', 40.52, -74.41, 100_000)
    assert match_cousub(named, '34023', index) is here
    assert match_cousub(town, '34099', index) is None
    assert match_cousub(town, '', index) is None
    far = Town('7', 'Edison', 'NJ', 'New Jersey', '023', 41.2, -74.41, 100_000)
    assert match_cousub(far, '34023', index) is None


def test_match_zillow_city_by_town_then_place_name():
    town, place = _town(name='Boise', state='ID'), _place(name='Boise City', state='ID')
    row = _zillow('Boise City', 'ID')
    assert match_zillow_city(town, place, 'Ada County', {('ID', 'boise city'): [row]}) is row
    assert match_zillow_city(town, place, 'Ada County', {}) is None


def test_match_zillow_city_same_name_resolves_by_county():
    lake, park = (
        _zillow('Georgetown', county='Lake County'),
        _zillow('Georgetown', county='Park County'),
    )
    cities = {('CO', 'georgetown'): [lake, park]}
    town, place = _town(name='Georgetown'), _place(name='Georgetown')
    assert match_zillow_city(town, place, 'Park County', cities) is park
    assert match_zillow_city(town, place, '', cities) is None
    assert match_zillow_city(town, place, 'Clear Creek County', cities) is None


def test_match_zillow_metros_by_lead_city_and_state():
    titles = {
        '19740': 'Denver-Aurora-Centennial, CO',
        '49180': 'Winston-Salem, NC',
        '35620': 'New York-Newark-Jersey City, NY-NJ',
        '99999': 'Nowhere, ZZ',
    }
    denver = ZillowRow('Denver, CO', 'CO', '', '', 'msa', 1.0, '2026-10')
    winston = ZillowRow('Winston-Salem, NC', 'NC', '', '', 'msa', 2.0, '2026-10')
    new_york = ZillowRow('New York, NY', 'NY', '', '', 'msa', 3.0, '2026-10')
    newark = ZillowRow('Newark, NJ', 'NJ', '', '', 'msa', 4.0, '2026-10')
    matched = match_zillow_metros(titles, [denver, winston, new_york, newark])
    assert matched == {'19740': denver, '49180': winston, '35620': new_york}


# --- build + write ----------------------------------------------------------------------


def _build() -> Build:
    """Build a tier from two Colorado towns and one New York borough."""
    towns = [
        _town(),
        _town(name='Twin Lakes', lat=39.08, lon=-106.38, population=200, source_id='2'),
        Town('3', 'Brooklyn', 'NY', 'New York', '047', 40.65, -73.95, 2_700_000),
        Town('4', 'New York City', 'NY', 'New York', '', 40.71, -74.0, 8_800_000),
        Town('5', 'Hamden', 'NY', 'New York', '047', 40.66, -73.95, 60_000),
    ]
    cousubs = {('NY', 'hamden'): [CensusPlace('3604735650', 'Hamden', 'NY', 40.66, -73.95, 5.0)]}
    places = {
        ('CO', 'leadville'): [_place()],
        ('NY', 'new york'): [
            CensusPlace('3651000', 'New York', 'NY', 40.66, -73.94, 19.0),
        ],
    }
    acs_income = {
        'us': 80000.0,
        'state:08': 95000.0,
        'county:08065': 96000.0,
        'place:0844320': 86000.0,
        'place:0899999': 1.0,
        'cousub:3604735650': 98000.0,
    }
    return build(
        towns,
        places,
        cousubs,
        {'CO': '08', 'NY': '36'},
        {'08065': 'Lake County', '36047': 'Kings County'},
        {'35620': 'New York-Newark-Jersey City, NY-NJ'},
        {'36047': '35620'},
        {'income': (acs_income, '2020-2024')},
        {
            'city': [_zillow('Leadville', county='Lake County', value=497000.0)],
            'county': [ZillowRow('Lake County', 'CO', '', '08065', 'county', 508000.0, '2026-10')],
            'metro': [
                ZillowRow('United States', '', '', '', 'country', 364000.0, '2026-10'),
                ZillowRow('New York, NY', 'NY', '', '', 'msa', 700000.0, '2026-10'),
            ],
            'state': [ZillowRow('Colorado', '', '', '', 'state', 524000.0, '2026-10')],
        },
    )


def test_build_links_each_town_to_its_starting_region():
    built = _build()
    assert dict(built.town_regions) == {
        '1': 'place:0844320',
        '2': 'county:08065',  # no Census place: starts at its county
        '3': 'county:36047',
        '4': 'place:3651000',
        '5': 'cousub:3604735650',  # no Census place, but a township of its county
    }


def test_build_regions_and_parents():
    regions = {row[0]: row for row in _build().regions}
    assert regions['place:0844320'][1:] == ('place', 'Leadville', 'county:08065', None)
    assert regions['county:08065'][1:] == ('county', 'Lake County', 'state:08', None)
    assert regions['state:08'][1:] == ('state', 'Colorado', 'us', None)
    # A borough's parent is the city; the city's is the state; both carry the metro.
    assert regions['county:36047'][3:] == ('place:3651000', 'metro:35620')
    assert regions['place:3651000'][3:] == ('state:36', 'metro:35620')
    assert regions['metro:35620'][1] == 'metro'
    assert regions['cousub:3604735650'][1:] == ('cousub', 'Hamden', 'county:36047', None)
    # Only places a town matched become regions.
    assert 'place:0899999' not in regions


def test_build_stats_only_for_known_regions():
    stats = {(rid, metric, source): value for rid, metric, source, value, _ in _build().stats}
    assert stats[('place:0844320', 'income', 'acs')] == 86000.0
    assert stats[('cousub:3604735650', 'income', 'acs')] == 98000.0
    assert stats[('place:0844320', 'home_value', 'zillow')] == 497000.0
    assert stats[('county:08065', 'home_value', 'zillow')] == 508000.0
    assert stats[('state:08', 'home_value', 'zillow')] == 524000.0
    assert stats[('us', 'home_value', 'zillow')] == 364000.0
    assert stats[('metro:35620', 'home_value', 'zillow')] == 700000.0
    assert not any(rid == 'place:0899999' for rid, _, _ in stats)


def test_write_replaces_the_tier_and_the_chain_reads_back(client):
    conn = get_connection()
    conn.execute(
        'INSERT INTO places_db.regions (region_id, kind, name, parent_id) '
        "VALUES ('place:old', 'place', 'Old', NULL)"
    )
    conn.commit()
    write(conn, _build())
    assert region_chain(conn, 'place:old') == []
    assert [r['name'] for r in region_chain(conn, 'place:0844320')] == [
        'Leadville',
        'Lake County',
        'Colorado',
        'United States',
    ]
    assert [r['kind'] for r in region_chain(conn, 'county:36047')] == [
        'county',
        'place',
        'state',
        'us',
    ]
    row = conn.execute(
        "SELECT value, period FROM places_db.region_stats WHERE region_id = 'place:0844320' "
        "AND metric = 'home_value' AND source = 'zillow'"
    ).fetchone()
    assert (row['value'], row['period']) == (497000.0, '2026-10')


def test_write_refuses_a_gutted_replace_unless_forced(client):
    conn = get_connection()
    conn.executemany(
        'INSERT INTO places_db.town_regions (source_id, region_id) VALUES (?, ?)',
        [(str(i), 'us') for i in range(SANITY_MIN_ROWS)],
    )
    conn.commit()
    with pytest.raises(SanityFloorError):
        write(conn, _build())
    assert conn.execute('SELECT count(*) FROM places_db.town_regions').fetchone()[0] == (
        SANITY_MIN_ROWS
    )
    write(conn, _build(), force=True)
    assert conn.execute('SELECT count(*) FROM places_db.town_regions').fetchone()[0] == 5


def test_read_towns_keeps_us_rows_with_admin_codes(client):
    conn = get_connection()
    rows = [
        Place(
            'populated_place',
            '5419384',
            None,
            'Denver',
            39.74,
            -104.98,
            'City',
            {'country': 'US', 'region': 'Colorado', 'admin1Code': 'CO', 'admin2Code': '031'},
            population=715_000,
        ),
        Place(
            'populated_place',
            '6173331',
            None,
            'Vancouver',
            49.25,
            -123.12,
            'City',
            {'country': 'CA', 'region': 'British Columbia', 'admin1Code': '02'},
            population=600_000,
        ),
        Place(
            'populated_place',
            '1',
            None,
            'Legacy',
            40.0,
            -105.0,
            'Village',
            {'country': 'US', 'region': 'Colorado'},
            population=700,
        ),
    ]
    load(conn, rows, [], source=GEONAMES_SOURCE, kind_ranks=GEONAMES_KIND_RANKS, force=True)
    assert read_towns(conn) == [
        Town('5419384', 'Denver', 'CO', 'Colorado', '031', 39.74, -104.98, 715_000)
    ]


def test_empty_sources_names_what_parsed_to_nothing():
    places = {('CO', 'leadville'): [_place()]}
    acs = {'income': ({'us': 80000.0}, '2020-2024'), 'home_value': ({'state:08': 1.0}, 'x')}
    zillow = {'city': [_zillow('Leadville')], 'county': []}
    counties, metros = {'08065': 'Lake County'}, {'1': 'A, CO'}
    assert empty_sources(places, places, counties, metros, acs, zillow) == [
        'ACS home_value',
        'Zillow county',
    ]
    assert empty_sources({}, {}, {}, {}, {}, {}) == [
        'Gazetteer places',
        'Gazetteer county subdivisions',
        'Gazetteer counties',
        'CBSA delineation',
    ]


# --- per diem + colleges ----------------------------------------------------------------


def _rate(city: str, state: str, county: str | None, jan: str = '125', jul: str = '173') -> dict:
    """A GSA lodging row: ``jan`` November–April, ``jul`` May–October."""
    months = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
    row = {m: (jul if 4 <= i <= 9 else jan) for i, m in enumerate(months)}
    return {**row, 'City': city, 'State': state, 'County': county, 'Meals': '80'}


def test_perdiem_stats_places_each_area_and_the_standard_rate():
    counties = {
        '08013': 'Boulder County',
        '08014': 'Broomfield County',
        '42043': 'Dauphin County',
        '51159': 'Richmond County',
        '11001': 'District of Columbia',
    }
    richmond = Town('9', 'Richmond', 'VA', 'Virginia', '760', 37.54, -77.44, 226_000)
    document = {
        'fiscal_year': 2027,
        'rates': [
            _rate('Standard Rate', 'AL', None, '113', '113'),
            _rate('Standard Rate', 'CO', None, '113', '113'),
            _rate('Boulder / Broomfield', 'CO', 'Boulder / Broomfield'),
            _rate('Harrisburg', 'PA', 'Dauphin  excluding Hershey', '130', '130'),
            _rate('Richmond', 'VA', 'City of Richmond', '150', '150'),
            _rate(
                'District of Columbia', 'DC', 'Washington DC (also the cities of …)', '203', '192'
            ),
            _rate('Nowhere', 'CO', 'Atlantis', '1', '1'),
        ],
    }
    report: Counter[str] = Counter()
    rows = perdiem_stats(
        document,
        {'CO': '08', 'PA': '42', 'VA': '51', 'DC': '11'},
        counties,
        [richmond],
        {'9': 'place:5167000'},
        report,
    )
    stats = {(rid, metric): value for rid, metric, _, value, _ in rows}
    assert stats[('county:08013', 'lodging_m01')] == 125.0
    assert stats[('county:08014', 'lodging_m07')] == 173.0
    assert stats[('us', lodging_metric(12))] == 113.0
    # Prose that names a county of the state still lands on it …
    assert stats[('county:42043', 'lodging_m06')] == 130.0
    # … but "City of Richmond" is the city, never Richmond County.
    assert stats[('place:5167000', 'lodging_m06')] == 150.0
    assert ('county:51159', 'lodging_m06') not in stats
    assert stats[('county:11001', 'lodging_m01')] == 203.0
    assert all(source == 'gsa' and period == 'FY2027' for _, _, source, _, period in rows)
    assert report == {'per diem areas': 4, 'per diem areas unplaced': 1}


def _school(city: str, size: int, lat: float, lon: float, **extra) -> dict:
    """A Scorecard record in Pennsylvania."""
    return {
        'school.city': city,
        'school.state': 'PA',
        'location.lat': lat,
        'location.lon': lon,
        'latest.student.size': size,
        'latest.student.grad_students': 0,
        **extra,
    }


def test_college_stats_pools_onto_the_real_town():
    towns = [
        Town('1', 'State College', 'PA', 'Pennsylvania', '027', 40.79, -77.86, 40_000),
        Town('2', 'University Park', 'PA', 'Pennsylvania', '027', 40.80, -77.86, 8_000),
        Town('3', 'Bellefonte', 'PA', 'Pennsylvania', '027', 40.91, -77.78, 6_000),
        Town('4', 'Hamlet', 'PA', 'Pennsylvania', '027', 40.80, -77.87, 50_000),
    ]
    links = {
        '1': 'place:4273808',
        '2': 'place:4279000',
        '3': 'place:4205256',
        '4': 'county:42027',  # no region of its own: never a college town
    }
    schools = [
        _school('University Park', 48_000, 40.80, -77.86),  # campus-only mailing city
        _school('State College', 500, 40.79, -77.86),
        _school('Bellefonte', 300, 40.91, -77.78),
        _school('Bellefonte', 900, 40.91, -77.78, **{'school.online_only': 1}),
        _school('Elsewhere', 700, 39.0, -75.0),
        _school('Bellefonte', 0, 40.91, -77.78),
    ]
    report: Counter[str] = Counter()
    rows = college_stats(schools, towns, links, report)
    assert {rid: value for rid, _, _, value, _ in rows} == {
        'place:4273808': 48_500.0,
        'place:4205256': 300.0,
    }
    assert report == {'colleges placed': 3, 'colleges without a town': 1}


def test_write_leaves_optional_sources_alone_when_not_rebuilt(client):
    conn = get_connection()
    first = _build()
    first.sources |= {'gsa'}
    first.stats.append(('us', 'lodging_m01', 'gsa', 113.0, 'FY2027'))
    write(conn, first)
    write(conn, _build(), force=True)  # no per-diem file this time
    assert (
        conn.execute("SELECT value FROM places_db.region_stats WHERE source = 'gsa'").fetchone()[0]
        == 113.0
    )
    rebuilt = _build()
    rebuilt.sources |= {'gsa'}
    write(conn, rebuilt, force=True)  # a per-diem file with nothing for this region
    assert (
        conn.execute("SELECT count(*) FROM places_db.region_stats WHERE source = 'gsa'").fetchone()[
            0
        ]
        == 0
    )
