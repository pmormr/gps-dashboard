"""Tests for the FBI crime pull's pure pieces (``tools/fetch_fbi_crime.py``).

Key resolution, the agency-list flattening, the per-call reduction (complete
years only), the resume file, and the transfer-document assembly — no network.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tools.fetch_fbi_crime import (
    KEY_NAME,
    compile_output,
    load_progress,
    parse_agencies,
    pool_years,
    reduce_offense,
    resolve_api_key,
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


def test_pool_years_defaults_to_the_last_complete_year() -> None:
    assert pool_years(today=datetime(2026, 12, 13, tzinfo=UTC)) == [2023, 2024, 2025]
    assert pool_years(2024) == [2022, 2023, 2024]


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


def test_reduce_offense_pools_complete_years() -> None:
    actuals = {**_months(2023, 1), **_months(2024, 2), **_months(2025, 3)}
    population = {**_months(2023, 6500), **_months(2024, 6600), **_months(2025, 6700)}
    reduced = reduce_offense(_payload(actuals, population), 'Powell Police Department', YEARS)
    assert reduced['count'] == 12 * (1 + 2 + 3)
    assert reduced['person_years'] == 6500 + 6600 + 6700
    assert reduced['years'] == YEARS
    assert reduced['us_rate'] == pytest.approx(12 * (30.0 + 31.0 + 29.0) / 3)


def test_reduce_offense_skips_partial_and_unpopulated_years() -> None:
    actuals = {
        **_months(2023, 1),
        **_months(2024, 2, n=7),  # reported seven months: not a year
        **_months(2025, None),  # listed but never reported
    }
    population = {**_months(2023, 6500), **_months(2024, 6600), **_months(2025, 6700)}
    reduced = reduce_offense(_payload(actuals, population), 'Powell Police Department', YEARS)
    assert (reduced['count'], reduced['person_years'], reduced['years']) == (12, 6500, [2023])
    # A complete year with no population cannot make a rate.
    no_pop = reduce_offense(
        _payload(_months(2023, 1), _months(2023, 0)), 'Powell Police Department', YEARS
    )
    assert no_pop['person_years'] == 0 and no_pop['years'] == []


def test_reduce_offense_unknown_agency_is_empty() -> None:
    reduced = reduce_offense(_payload(_months(2023, 1), _months(2023, 6500)), 'Elsewhere PD', YEARS)
    assert reduced['count'] == 0 and reduced['person_years'] == 0
    assert reduced['us_rate'] is not None


def test_load_progress_filters_by_span_and_survives_a_torn_line(tmp_path: Path) -> None:
    path = tmp_path / 'progress.jsonl'
    keep = {'span': '2023-2025', 'ori': 'A', 'offense': 'violent-crime', 'reduced': {'count': 1}}
    other = {'span': '2022-2024', 'ori': 'B', 'offense': 'violent-crime', 'reduced': {'count': 2}}
    path.write_text(json.dumps(keep) + '\n' + json.dumps(other) + '\n{"span": "2023-20')
    assert load_progress(path, YEARS) == {('A', 'violent-crime'): {'count': 1}}
    assert load_progress(tmp_path / 'absent.jsonl', YEARS) == {}


def test_compile_output_keeps_agencies_with_usable_data() -> None:
    agencies = [
        {'ori': 'A', 'name': 'A PD', 'type': 'City', 'state': 'WY', 'counties': 'X'},
        {'ori': 'B', 'name': 'B PD', 'type': 'City', 'state': 'WY', 'counties': 'X'},
        {'ori': 'C', 'name': 'C PD', 'type': 'City', 'state': 'WY', 'counties': 'X'},
    ]
    done = {
        ('A', 'violent-crime'): {
            'count': 6,
            'person_years': 3000,
            'years': YEARS,
            'us_rate': 360.0,
        },
        ('A', 'property-crime'): {'count': 0, 'person_years': 0, 'years': [], 'us_rate': 1750.0},
        ('B', 'violent-crime'): {'count': 0, 'person_years': 0, 'years': [], 'us_rate': 360.0},
    }
    out = compile_output(agencies, done, YEARS)
    assert out['period'] == '2023-2025'
    assert out['us'] == {'violent-crime': 360.0, 'property-crime': 1750.0}
    (row,) = out['agencies']
    assert row['ori'] == 'A'
    assert row['offenses'] == {'violent-crime': {'count': 6, 'person_years': 3000, 'years': 3}}
