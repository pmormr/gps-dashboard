"""Tests for the FBI crime importer (``tools/import_fbi_crime.py``).

Agency → region mapping (name parsing, county-confirmed and distance-confirmed
town matches), the county/metro/state pooling, the newest-years pool and the
yearly series, the population floor, and the source-scoped replace against
the isolated temp sidecar.
"""

from __future__ import annotations

from typing import Any

import pytest

from api.db import get_connection
from tools.import_fbi_crime import (
    MIN_POPULATION,
    SANITY_MIN_ROWS,
    Build,
    Pool,
    SanityFloorError,
    agency_town_names,
    agency_years,
    believable_years,
    build,
    match_city_agency,
    pool_recent,
    town_coverage,
    wider_regions,
    write,
)
from tools.import_town_stats import Build as TownBuild
from tools.import_town_stats import Town, county_key
from tools.import_town_stats import write as write_town_stats

PERIOD = '2023-2025'


def _town(source_id: str, name: str, county: str = '021', population: int = 65000) -> Town:
    """A Wyoming town near Cheyenne."""
    return Town(source_id, name, 'WY', 'Wyoming', county, 41.14, -104.82, population)


def _agency(
    name: str,
    kind: str = 'City',
    counties: str = 'LARAMIE',
    violent: dict[str, list[float]] | None = None,
    lat: float | None = 41.14,
    lon: float | None = -104.82,
) -> dict[str, Any]:
    """A transfer-file agency with violent-crime years (year → [offenses, population])."""
    if violent is None:
        violent = {'2023': [200.0, 65000.0], '2024': [200.0, 65000.0], '2025': [200.0, 65000.0]}
    return {
        'ori': name,
        'name': name,
        'type': kind,
        'state': 'WY',
        'counties': counties,
        'lat': lat,
        'lon': lon,
        'offenses': {'violent-crime': violent} if violent else {},
    }


def _document(agencies: list[dict[str, Any]]) -> dict[str, Any]:
    """A transfer document for 2000–2025 with a flat national rate."""
    return {
        'years': [2000, 2025],
        'us': {'violent-crime': {'2010': 400.0, '2023': 380.0, '2024': 360.0, '2025': 340.0}},
        'agencies': agencies,
    }


REGIONS: dict[str, dict[str, Any]] = {
    'us': {'kind': 'us', 'name': 'United States', 'parent_id': None, 'metro_id': None},
    'state:56': {'kind': 'state', 'name': 'Wyoming', 'parent_id': 'us', 'metro_id': None},
    'metro:16940': {'kind': 'metro', 'name': 'Cheyenne, WY', 'parent_id': 'us', 'metro_id': None},
    'county:56021': {
        'kind': 'county',
        'name': 'Laramie County',
        'parent_id': 'state:56',
        'metro_id': 'metro:16940',
    },
    'county:56027': {
        'kind': 'county',
        'name': 'Niobrara County',
        'parent_id': 'state:56',
        'metro_id': None,
    },
    'place:5613900': {
        'kind': 'place',
        'name': 'Cheyenne',
        'parent_id': 'county:56021',
        'metro_id': None,
    },
    'place:5648175': {
        'kind': 'place',
        'name': 'Lusk',
        'parent_id': 'county:56027',
        'metro_id': None,
    },
}
TOWNS = [_town('1', 'Cheyenne'), _town('2', 'Lusk', county='027', population=1500)]
TOWN_REGIONS = {'1': 'place:5613900', '2': 'place:5648175'}


def test_agency_town_names() -> None:
    assert agency_town_names('Powell Police Department') == ['Powell', 'Powell City']
    assert agency_town_names('Ambler Borough Police Department, Montgomery County')[:2] == [
        'Ambler Borough',
        'Ambler',
    ]
    assert agency_town_names('New York City Police Department')[:2] == [
        'New York City',
        'New York',
    ]
    assert agency_town_names('Nashville Metropolitan Police Department')[0] == 'Nashville'
    assert agency_town_names('Metropolitan Nashville Police Department')[0] == 'Nashville'
    assert agency_town_names('Pittsburgh Bureau of Police')[0] == 'Pittsburgh'
    assert 'Charlotte' in agency_town_names('Charlotte-Mecklenburg Police Department')
    assert 'West Valley City' in agency_town_names('West Valley Police Department')
    assert 'Edison' in agency_town_names('Edison Township Police Department')
    assert agency_town_names("Park County Sheriff's Office") == []


def test_county_key_drops_the_county_word() -> None:
    assert county_key('Laramie County') == county_key('LARAMIE') == 'laramie'
    assert county_key('Orleans Parish') == 'orleans'
    assert county_key('St. Louis County') == county_key('SAINT LOUIS')


def test_pool_rate_and_mean_population() -> None:
    pool = Pool(600.0, 195000.0, 3).plus(Pool(100.0, 105000.0, 3))
    assert pool.population == pytest.approx(100000.0)
    assert pool.rate == pytest.approx(700 / 300000 * 100000)
    assert Pool().rate == 0.0 and Pool().population == 0.0


def test_agency_years_skips_years_without_residents() -> None:
    agency = _agency('Cheyenne PD', violent={'2024': [5.0, 0.0], '2025': [7.0, 65000.0]})
    assert agency_years(agency) == {'violent_crime': {2025: Pool(7.0, 65000.0, 1)}}
    assert agency_years(_agency('Silent PD', violent={})) == {}


def test_pool_recent_takes_the_newest_years_that_have_data() -> None:
    years = {2010: Pool(900.0, 1.0, 1), 2023: Pool(10.0, 3000.0, 1), 2025: Pool(20.0, 3100.0, 1)}
    assert pool_recent(years, 2025) == Pool(30.0, 6100.0, 2)
    assert pool_recent({2010: Pool(1.0, 1.0, 1)}, 2025) == Pool(0, 0, 0)


def test_match_city_agency_prefers_the_town_in_its_county() -> None:
    here, elsewhere = _town('1', 'Cheyenne'), _town('9', 'Cheyenne', county='005', population=9)
    towns = {('WY', 'cheyenne'): [elsewhere, here]}
    town_county = {'1': 'county:56021', '9': 'county:56005'}
    agency = _agency('Cheyenne Police Department', lat=None, lon=None)
    assert match_city_agency(agency, towns, town_county, ['county:56021']) is here
    # No county to confirm and no coordinates: no match.
    assert match_city_agency(agency, towns, town_county, []) is None


def test_match_city_agency_falls_back_to_distance() -> None:
    towns = {('WY', 'cheyenne'): [_town('1', 'Cheyenne')]}
    near = _agency('Cheyenne Police Department')
    far = _agency('Cheyenne Police Department', lat=44.8, lon=-107.0)
    assert match_city_agency(near, towns, {}, []) is towns[('WY', 'cheyenne')][0]
    assert match_city_agency(far, towns, {}, []) is None


def test_build_pools_the_county_across_city_and_sheriff() -> None:
    sheriff = {y: [50.0, 35000.0] for y in ('2023', '2024', '2025')}
    township = {y: [1.0, 300.0] for y in ('2023', '2024', '2025')}
    document = _document(
        [
            _agency('Cheyenne Police Department'),
            _agency("Laramie County Sheriff's Office", kind='County', violent=sheriff),
            _agency('Burns Township Police Department', violent=township),
        ]
    )
    built = build(document, TOWNS, TOWN_REGIONS, REGIONS)
    stats = {(rid, metric): value for rid, metric, _, value, _ in built.stats}
    assert stats[('place:5613900', 'violent_crime')] == pytest.approx(600 / 195000 * 1e5)
    pooled = 753 / 300900 * 1e5
    assert stats[('county:56021', 'violent_crime')] == pytest.approx(pooled)
    # The county's metro and the state pool the same three agencies here.
    assert stats[('metro:16940', 'violent_crime')] == pytest.approx(pooled)
    assert stats[('state:56', 'violent_crime')] == pytest.approx(pooled)
    # The national figure is the mean of the pooled years, like every region's.
    assert stats[('us', 'violent_crime')] == pytest.approx(360.0)
    assert all(source == 'fbi' and period == PERIOD for _, _, source, _, period in built.stats)
    assert built.report['city agencies matched to a town'] == 1


def test_build_places_a_countyless_agency_by_its_town() -> None:
    document = _document([_agency('Cheyenne Police Department', counties='NOT SPECIFIED')])
    built = build(document, TOWNS, TOWN_REGIONS, REGIONS)
    stats = {(rid, metric): value for rid, metric, _, value, _ in built.stats}
    rate = 600 / 195000 * 1e5
    assert stats[('place:5613900', 'violent_crime')] == pytest.approx(rate)
    assert stats[('county:56021', 'violent_crime')] == pytest.approx(rate)
    assert stats[('metro:16940', 'violent_crime')] == pytest.approx(rate)
    assert built.report['agencies without a county'] == 1


def test_wider_regions_reads_the_metro_off_a_town_with_no_county() -> None:
    regions = {
        **REGIONS,
        'place:5699999': {
            'kind': 'place',
            'name': 'Five Boroughs',
            'parent_id': 'state:56',
            'metro_id': 'metro:16940',
        },
    }
    assert wider_regions('place:5699999', regions) == ['metro:16940']
    assert wider_regions('place:5613900', regions) == ['county:56021', 'metro:16940']
    assert wider_regions('place:5648175', regions) == ['county:56027']
    assert wider_regions('', regions) == []


def test_build_writes_one_series_row_per_year() -> None:
    history = {'2010': [100.0, 50000.0], '2024': [200.0, 65000.0], '2025': [220.0, 65000.0]}
    built = build(
        _document([_agency('Cheyenne Police Department', violent=history)]),
        TOWNS,
        TOWN_REGIONS,
        REGIONS,
    )
    series = {(rid, period): value for rid, metric, _, period, value in built.series if metric}
    assert series[('place:5613900', '2010')] == pytest.approx(200.0)
    assert series[('place:5613900', '2025')] == pytest.approx(220 / 65000 * 1e5)
    assert ('place:5613900', '2023') not in series
    assert series[('us', '2010')] == 400.0
    # The current figure pools only the newest years that have data (2024 + 2025).
    stats = {(rid, metric): value for rid, metric, _, value, _ in built.stats}
    assert stats[('place:5613900', 'violent_crime')] == pytest.approx(420 / 130000 * 1e5)


def test_build_drops_a_county_year_its_main_department_missed() -> None:
    steady = {str(y): [650.0, 65000.0] for y in range(2019, 2026)}
    city = {y: pair for y, pair in steady.items() if y != '2022'}
    sheriff = {str(y): [4.0, 30000.0] for y in range(2019, 2026)}
    built = build(
        _document(
            [
                _agency('Cheyenne Police Department', violent=city),
                _agency("Laramie County Sheriff's Office", kind='County', violent=sheriff),
            ]
        ),
        TOWNS,
        TOWN_REGIONS,
        REGIONS,
    )
    county = {period for rid, _, _, period, _ in built.series if rid == 'county:56021'}
    # 2022 would be the sheriff alone: a third of the county's usual residents.
    assert county == {'2019', '2020', '2021', '2023', '2024', '2025'}


def test_believable_years_drops_a_same_sized_stand_in_and_keeps_small_counts() -> None:
    years = {year: Pool(650.0, 65000.0, 1) for year in range(2019, 2026)}
    years[2022] = Pool(8.0, 60000.0, 1)
    assert believable_years(years).keys() == set(range(2019, 2026)) - {2022}
    quiet = {2024: Pool(5.0, 3000.0, 1), 2025: Pool(0.0, 3000.0, 1)}
    assert believable_years(quiet).keys() == {2024, 2025}
    assert believable_years({}) == {}


def test_build_leaves_small_regions_to_their_parents() -> None:
    small = {y: [3.0, MIN_POPULATION - 100] for y in ('2023', '2024', '2025')}
    document = _document(
        [
            _agency('Lusk Police Department', counties='NIOBRARA', violent=small),
            _agency('Cheyenne Police Department'),
        ]
    )
    built = build(document, TOWNS, TOWN_REGIONS, REGIONS)
    regions = {rid for rid, *_ in built.stats}
    assert 'place:5648175' not in regions and 'county:56027' not in regions
    assert {'place:5613900', 'state:56'} <= regions
    assert built.report['place under the population floor'] == 1
    assert not any(rid == 'place:5648175' for rid, *_ in built.series)
    assert town_coverage(built, TOWN_REGIONS) == {'own': 1, 'wider': 1}


def test_write_replaces_only_the_fbi_rows(client) -> None:
    conn = get_connection()
    insert = (
        'INSERT INTO places_db.region_stats (region_id, metric, source, value, period, synced_at) '
        'VALUES (?, ?, ?, ?, ?, ?)'
    )
    conn.execute(insert, ('us', 'income', 'acs', 80000.0, '2020-2024', 'T'))
    conn.execute(insert, ('us', 'violent_crime', 'fbi', 999.0, 'old', 'T'))
    conn.execute(insert, ('place:gone', 'violent_crime', 'fbi', 1.0, 'old', 'T'))
    conn.commit()
    conn.execute(
        'INSERT INTO places_db.region_series (region_id, metric, source, period, value) '
        "VALUES ('us', 'violent_crime', 'fbi', '1999', 1.0)"
    )
    conn.commit()
    write(
        conn,
        Build(
            stats=[('us', 'violent_crime', 'fbi', 360.0, PERIOD)],
            series=[('us', 'violent_crime', 'fbi', '2025', 340.0)],
        ),
    )
    series = [tuple(r) for r in conn.execute('SELECT period, value FROM places_db.region_series')]
    assert series == [('2025', 340.0)]
    rows = {
        (r['region_id'], r['metric'], r['source']): r['value']
        for r in conn.execute('SELECT * FROM places_db.region_stats')
    }
    assert rows == {('us', 'income', 'acs'): 80000.0, ('us', 'violent_crime', 'fbi'): 360.0}


def test_town_stats_write_keeps_the_fbi_rows(client) -> None:
    conn = get_connection()
    write(conn, Build(stats=[('us', 'violent_crime', 'fbi', 360.0, PERIOD)]))
    write_town_stats(
        conn,
        TownBuild(
            regions=[('us', 'us', 'United States', None, None)],
            stats=[('us', 'income', 'acs', 80000.0, '2020-2024')],
            town_regions=[],
        ),
    )
    sources = {r['source'] for r in conn.execute('SELECT source FROM places_db.region_stats')}
    assert sources == {'acs', 'fbi'}


def test_write_refuses_a_gutted_file_unless_forced(client) -> None:
    conn = get_connection()
    conn.executemany(
        'INSERT INTO places_db.region_stats (region_id, metric, source, value, period, synced_at) '
        "VALUES (?, 'violent_crime', 'fbi', 1, 'old', 'T')",
        [(f'place:{i}',) for i in range(SANITY_MIN_ROWS)],
    )
    conn.commit()
    thin = Build(stats=[('us', 'violent_crime', 'fbi', 360.0, PERIOD)])
    with pytest.raises(SanityFloorError):
        write(conn, thin)
    write(conn, thin, force=True)
    assert conn.execute('SELECT count(*) FROM places_db.region_stats').fetchone()[0] == 1
