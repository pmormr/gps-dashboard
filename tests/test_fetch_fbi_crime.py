"""Tests for the FBI crime pull's pure pieces (``tools/fetch_fbi_crime.py``).

Key resolution, the agency-list flattening, the per-call reduction (complete
years only), the incremental year windows and record merging, the resume
file, and the transfer-document assembly — no network.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from common.datagov import KEY_NAME, find_api_key, resolve_api_key
from tools.fetch_fbi_crime import (
    RECORD_VERSION,
    START_YEAR,
    agency_totals,
    compile_output,
    load_progress,
    merge_record,
    needed_window,
    off_years,
    parse_agencies,
    partial_years,
    reduce_offense,
    unreported_months,
    year_span,
)

YEARS = [2023, 2024, 2025]


def _months(year: int, value: Any, n: int = 12) -> dict[str, Any]:
    """``MM-YYYY`` → value for the first ``n`` months of ``year``."""
    return {f'{m:02d}-{year}': value for m in range(1, n + 1)}


def _payload(actuals: dict[str, Any], population: dict[str, Any]) -> dict[str, Any]:
    """A ``summarized/agency`` response for "Powell Police Department"."""
    us = {**_months(2023, 30.0), **_months(2024, 31.0), **_months(2025, 29.0)}
    return {
        'offenses': {
            'rates': {'United States Offenses': us, 'Wyoming Offenses': _months(2023, 15.0)},
            'actuals': {
                'Powell Police Department Offenses': actuals,
                'Powell Police Department Clearances': _months(2023, 99),
            },
        },
        'populations': {
            'population': {
                'Wyoming': _months(2023, 584057),
                'United States': _months(2023, 338357687),
                'Powell Police Department': population,
            }
        },
    }


def test_resolve_api_key_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / 'gps-datagov'
    env_file.write_text(f"# comment\n{KEY_NAME}='from-file'\n")
    monkeypatch.delenv(KEY_NAME, raising=False)
    assert resolve_api_key(None, env_file) == 'from-file'
    monkeypatch.setenv(KEY_NAME, 'from-env\n')
    assert resolve_api_key(None, env_file) == 'from-env'
    assert resolve_api_key('from-cli', env_file) == 'from-cli'


def test_resolve_api_key_missing_everywhere_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(KEY_NAME, raising=False)
    with pytest.raises(SystemExit):
        resolve_api_key(None, tmp_path / 'absent')
    assert find_api_key(None, tmp_path / 'absent') is None


def test_year_span_runs_from_the_start_year_to_the_last_complete_year() -> None:
    span = year_span(today=datetime(2026, 12, 13, tzinfo=UTC))
    assert (span[0], span[-1]) == (START_YEAR, 2025)
    assert year_span(2024, 2022) == [2022, 2023, 2024]


def test_parse_agencies_keeps_city_and_county_once() -> None:
    powell = {
        'ori': 'WY0150200',
        'agency_name': 'Powell Police Department',
        'agency_type_name': 'City',
        'state_abbr': 'WY',
        'counties': 'PARK',
        'latitude': 44.75,
        'longitude': -108.75,
    }
    payload = {
        'PARK': [
            powell,
            {'ori': 'WY0150000', 'agency_name': 'Park County SO', 'agency_type_name': 'County'},
            {
                'ori': 'WYWHP0000',
                'agency_name': 'Highway Patrol',
                'agency_type_name': 'State Police',
            },
            {'agency_name': 'No ORI', 'agency_type_name': 'City'},
        ],
        'BIG HORN': [powell],
    }
    agencies = parse_agencies(payload)
    assert [a['ori'] for a in agencies] == ['WY0150200', 'WY0150000']
    assert agencies[0] == {
        'ori': 'WY0150200',
        'name': 'Powell Police Department',
        'type': 'City',
        'state': 'WY',
        'counties': 'PARK',
        'lat': 44.75,
        'lon': -108.75,
    }


def test_reduce_offense_keeps_each_complete_year() -> None:
    actuals = {**_months(2023, 1), **_months(2024, 2), **_months(2025, 3)}
    population = {**_months(2023, 6500), **_months(2024, 6600), **_months(2025, 6700)}
    reduced = reduce_offense(_payload(actuals, population), 'Powell Police Department', YEARS)
    assert reduced['years'] == {
        '2023': [[1] * 12, 6500],
        '2024': [[2] * 12, 6600],
        '2025': [[3] * 12, 6700],
    }
    assert reduced['us'] == {
        '2023': pytest.approx(360.0),
        '2024': pytest.approx(372.0),
        '2025': pytest.approx(348.0),
    }


def test_reduce_offense_skips_partial_and_unpopulated_years() -> None:
    actuals = {
        **_months(2023, 1),
        **_months(2024, 2, n=7),  # reported seven months: not a year
        **_months(2025, None),  # listed but never reported
    }
    population = {**_months(2023, 6500), **_months(2024, 6600), **_months(2025, 6700)}
    reduced = reduce_offense(_payload(actuals, population), 'Powell Police Department', YEARS)
    assert reduced['years'] == {'2023': [[1] * 12, 6500]}
    # A complete year with no population cannot make a rate.
    no_pop = reduce_offense(
        _payload(_months(2023, 1), _months(2023, 0)), 'Powell Police Department', YEARS
    )
    assert no_pop['years'] == {}


def test_reduce_offense_unknown_agency_is_empty() -> None:
    reduced = reduce_offense(_payload(_months(2023, 1), _months(2023, 6500)), 'Elsewhere PD', YEARS)
    assert reduced['years'] == {} and reduced['us']


def _steady(count: int, years: range, population: int = 50_000) -> dict[str, list[Any]]:
    """A record's ``years`` with ``count`` offenses every month of ``years``."""
    return {str(year): [[count] * 12, population] for year in years}


def _totals(count: float, years: range, population: int = 50_000) -> dict[str, list[float]]:
    """Yearly ``[offenses, population]`` with the same ``count`` every year."""
    return {str(year): [count, population] for year in years}


def test_unreported_months_are_the_ones_far_below_their_year() -> None:
    assert unreported_months([40] * 11 + [2]) == {11}
    assert unreported_months([40, 38, 0, 41] + [40] * 8) == {2}
    # Filed until April only: the busier half still sets the scale.
    assert unreported_months([40, 38, 41, 39] + [0] * 8) == set(range(4, 12))
    # A skipped year has no scale of its own; off_years has to catch it.
    assert unreported_months([0] * 12) == set()


def test_unreported_months_leaves_small_counts_alone() -> None:
    assert unreported_months([0, 1, 0, 2, 0, 0, 3, 1, 0, 0, 1, 0]) == set()
    assert unreported_months([6, 0, 5, 7, 9, 4, 8, 6, 0, 7, 5, 6]) == set()


def test_off_years_flags_a_year_far_off_its_neighbours() -> None:
    totals = _totals(480, range(2015, 2026))
    totals['2019'] = [0, 50_000]  # skipped the year
    totals['2021'] = [10, 50_000]  # a trickle
    totals['2023'] = [4800, 50_000]  # a mis-keyed count
    assert off_years(totals, {}) == {'2019', '2021', '2023'}


def test_off_years_compares_a_stranded_year_with_all_the_others() -> None:
    totals: dict[str, list[float]] = {
        '2001': [33, 18_000],
        **_totals(250, range(2010, 2016), 18_000),
    }
    assert off_years(totals, {}) == {'2001'}


def test_off_years_judges_a_spike_by_its_own_size() -> None:
    small = _totals(30, range(2012, 2019), population=1900)
    small['2015'] = [1519, 1900]
    assert off_years(small, {}) == {'2015'}
    # ... but not a step up from years that were themselves next to nothing.
    stepped = {**_totals(0, range(2012, 2016), 9000), **_totals(60, range(2016, 2020), 9000)}
    assert off_years(stepped, {}) == set()


def test_off_years_flags_a_crime_free_year_with_nothing_to_compare() -> None:
    us = {'2021': 1500.0, '2022': 1500.0}
    totals = {'2021': [0, 19_000], '2022': [3, 19_000]}
    assert off_years(totals, us) == {'2021', '2022'}
    # The same zeros prove nothing where the national rate expects few offenses.
    assert off_years({'2021': [0, 2000]}, us) == set()
    assert off_years(totals, {'2021': 150.0, '2022': 150.0}) == set()


def test_off_years_leaves_small_counts_and_real_change_alone() -> None:
    quiet = _totals(12, range(2015, 2026), population=3000)
    quiet['2020'] = [0, 3000]
    assert off_years(quiet, {'2020': 300.0}) == set()
    # Halving over a few years, and a jurisdiction that tripled, are not gaps.
    falling = {str(2015 + i): [round(720 * 0.85**i), 50_000] for i in range(10)}
    assert off_years(falling, {}) == set()
    grown = {**_totals(240, range(2015, 2020), 20_000), **_totals(720, range(2020, 2026), 60_000)}
    assert off_years(grown, {}) == set()


def test_partial_years_need_a_short_total_as_well_as_empty_months() -> None:
    years = _steady(50, range(2018, 2026))
    years['2019'] = [[50] * 7 + [0] * 5, 50_000]  # stopped filing in August
    years['2021'] = [[0, 0, 150] * 4, 50_000]  # filed quarterly: the total is sound
    years['2023'] = [[50] * 11 + [0], 50_000]  # one month short: close enough
    assert partial_years(years) == {'2019'}


def test_partial_years_with_nothing_to_compare_go_by_the_months() -> None:
    assert partial_years({'2024': [[50] * 7 + [0] * 5, 50_000]}) == {'2024'}
    assert partial_years({'2024': [[50] * 10 + [0, 0], 50_000]}) == set()


def test_agency_totals_drops_a_bad_year_for_both_offenses() -> None:
    violent = _steady(2, range(2018, 2026))
    theft = _steady(50, range(2018, 2026))
    theft['2021'] = [[50] * 7 + [0] * 5, 50_000]  # stopped filing in August
    theft['2023'] = [[0] * 12, 50_000]  # skipped
    totals = agency_totals(
        {
            'violent-crime': {'years': violent, 'us': {}},
            'property-crime': {'years': theft, 'us': {}},
        }
    )
    kept = ['2018', '2019', '2020', '2022', '2024', '2025']
    assert list(totals['property-crime']) == kept
    assert list(totals['violent-crime']) == kept
    assert totals['property-crime']['2020'] == [600, 50_000]
    assert totals['violent-crime']['2020'] == [24, 50_000]


def test_needed_window_asks_only_for_what_is_missing() -> None:
    assert needed_window(None, YEARS) == (2023, 2025)
    assert needed_window({'from': 2023, 'to': 2025}, YEARS) is None
    assert needed_window({'from': 2000, 'to': 2026}, YEARS) is None
    # Ends early: extend from its last year, which is asked again for revisions.
    assert needed_window({'from': 2023, 'to': 2024}, YEARS) == (2024, 2025)
    # Starts late: the whole span again.
    assert needed_window({'from': 2024, 'to': 2025}, YEARS) == (2023, 2025)


def test_merge_record_replaces_the_asked_years_and_keeps_the_rest() -> None:
    old = {
        'ori': 'A',
        'offense': 'violent-crime',
        'from': 2023,
        'to': 2024,
        'years': {'2023': [10, 6500], '2024': [11, 6600]},
        'us': {'2023': 360.0, '2024': 372.0},
    }
    fresh = {'years': {'2025': [12, 6700]}, 'us': {'2024': 370.0, '2025': 348.0}}
    merged = merge_record(old, fresh, 'A', 'violent-crime', (2024, 2025))
    assert (merged['from'], merged['to']) == (2023, 2025)
    # 2024 was re-asked and the agency no longer reports it: it drops out.
    assert merged['years'] == {'2023': [10, 6500], '2025': [12, 6700]}
    assert merged['us'] == {'2023': 360.0, '2024': 370.0, '2025': 348.0}
    first = merge_record(None, fresh, 'A', 'violent-crime', (2024, 2025))
    assert (first['from'], first['to'], first['ori']) == (2024, 2025, 'A')
    assert first['v'] == RECORD_VERSION


def test_load_progress_takes_the_last_record_and_survives_a_torn_line(tmp_path: Path) -> None:
    path = tmp_path / 'calls.jsonl'
    early = {
        'v': RECORD_VERSION,
        'ori': 'A',
        'offense': 'violent-crime',
        'from': 2023,
        'to': 2024,
        'years': {},
    }
    late = {**early, 'to': 2025, 'years': {'2025': [[1] * 12, 2]}}
    stale = {**late, 'v': RECORD_VERSION - 1, 'offense': 'property-crime'}
    lines = [json.dumps(early), json.dumps(late), json.dumps(stale), '{"ori": "B", "off']
    path.write_text('\n'.join(lines))
    assert load_progress(path) == {('A', 'violent-crime'): late}
    assert load_progress(tmp_path / 'absent.jsonl') == {}


def test_compile_output_keeps_agencies_with_a_complete_year() -> None:
    agencies = [
        {'ori': 'A', 'name': 'A PD', 'type': 'City', 'state': 'WY', 'counties': 'X'},
        {'ori': 'B', 'name': 'B PD', 'type': 'City', 'state': 'WY', 'counties': 'X'},
        {'ori': 'C', 'name': 'C PD', 'type': 'City', 'state': 'WY', 'counties': 'X'},
    ]
    done: dict[tuple[str, str], dict[str, Any]] = {
        ('A', 'violent-crime'): {
            'years': {
                '2019': [[9] + [0] * 11, 900],
                '2024': [[0] * 10 + [1, 1], 1000],
                '2025': [[1, 0, 1, 0, 1, 0, 1, 0, 0, 0, 0, 0], 1000],
            },
            'us': {'2024': 363.0, '2025': 330.0},
        },
        ('A', 'property-crime'): {'years': {}, 'us': {'2025': 1552.0}},
        ('B', 'violent-crime'): {'years': {}, 'us': {'2025': 330.0}},
    }
    out = compile_output(agencies, done, YEARS)
    assert out['years'] == [2023, 2025]
    assert out['us'] == {
        'violent-crime': {'2024': 363.0, '2025': 330.0},
        'property-crime': {'2025': 1552.0},
    }
    (row,) = out['agencies']
    assert row['ori'] == 'A'
    # 2019 is on disk but outside the wanted span.
    assert row['offenses'] == {'violent-crime': {'2024': [2, 1000], '2025': [4, 1000]}}


def test_compile_output_carries_the_believable_years_only() -> None:
    agencies = [{'ori': 'A', 'name': 'A PD', 'type': 'City', 'state': 'WY', 'counties': 'X'}]
    theft = _steady(50, range(2019, 2026))
    theft['2021'] = [[0] * 12, 50_000]
    done: dict[tuple[str, str], dict[str, Any]] = {
        ('A', 'violent-crime'): {'years': _steady(1, range(2019, 2026)), 'us': {}},
        ('A', 'property-crime'): {'years': theft, 'us': {}},
    }
    (row,) = compile_output(agencies, done, list(range(2020, 2026)))['agencies']
    kept = ['2020', '2022', '2023', '2024', '2025']
    assert list(row['offenses']['violent-crime']) == kept
    assert list(row['offenses']['property-crime']) == kept
    assert row['offenses']['property-crime']['2022'] == [600, 50_000]
