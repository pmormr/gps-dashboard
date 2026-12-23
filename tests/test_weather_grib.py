"""Tests for the pure-Python GRIB2 reader, over synthetic messages.

A real RTMA / NDFD message is 1–6 MB, so the fixtures are built here by a
small encoder written from the WMO templates — forward (difference, group,
pack), where the reader works backward. That shares the *reading of the
spec* with the reader; ``tools/grib_validate.py`` is the check against real
messages.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from grib_encoder import (
    NX,
    NY,
    REFERENCE,
    complex_packed,
    grib_message,
    grid_section,
    section,
    sign_magnitude,
    simple_packed,
)

from weather import grib
from weather.grib import GribError


def _rows(field: grib.IndexedField) -> list[list[int]]:
    nx = field.grid.nx
    return [list(field.data[r * nx : (r + 1) * nx]) for r in range(field.grid.ny)]


def _identity(value: float) -> int:
    """The value itself as its index, clamped like a real scale clamps."""
    return min(255, max(1, round(value)))


#: A 7×5 field of small distinct integers, in scan order (south row first).
FIELD = [1 + (3 * n * n + 7 * n) % 200 for n in range(NX * NY)]
SOUTH_FIRST = [FIELD[r * NX : (r + 1) * NX] for r in range(NY)]


def test_grid_and_times_are_read():
    field = grib.decode_indexed(grib_message(simple_packed(FIELD, 8), lead=6), _identity)
    grid = field.grid
    assert (grid.nx, grid.ny) == (NX, NY)
    assert grid.lat1 == pytest.approx(19.229)
    assert grid.lon1 == pytest.approx(233.723448)
    assert grid.lon_v == pytest.approx(265.0)
    assert (grid.lat_in1, grid.lat_in2) == (25.0, 25.0)
    assert grid.dx == pytest.approx(2539.703)
    assert grid.radius == 6_371_200.0
    assert field.reference_time == REFERENCE
    assert field.forecast == timedelta(hours=6)
    assert field.valid_time == REFERENCE + timedelta(hours=6)


def test_named_sphere_and_negative_latitude():
    sec3 = bytearray(grid_section(shape=6))
    sec3[38:42] = sign_magnitude(-12_500_000, 4)
    grid, _scan = grib.parse_grid(bytes(sec3))
    assert grid.radius == 6_371_229.0
    assert grid.lat1 == -12.5


@pytest.mark.parametrize('unit, expected', [(0, timedelta(minutes=90)), (2, timedelta(days=90))])
def test_forecast_lead_units(unit, expected):
    message = grib_message(simple_packed(FIELD, 8), lead=90, lead_unit=unit)
    assert grib.decode_indexed(message, _identity).forecast == expected


@pytest.mark.parametrize('nbits', [8, 9, 11, 13, 16])
def test_simple_packing_round_trips_and_lands_north_up(nbits):
    field = grib.decode_indexed(grib_message(simple_packed(FIELD, nbits)), _identity)
    assert _rows(field) == SOUTH_FIRST[::-1]


def test_simple_packing_applies_reference_and_scales():
    """value = (R + x · 2^E) / 10^D — here (5 + x/2) / 10."""
    raw = [n * 20 for n in range(1, NX * NY + 1)]
    field = grib.decode_indexed(grib_message(simple_packed(raw, 13, ref=5.0, e=-1, d=1)), _identity)
    expected = [round((5 + x / 2) / 10) for x in raw]
    assert _rows(field)[::-1] == [expected[r * NX : (r + 1) * NX] for r in range(NY)]


def test_zero_width_simple_packing_is_a_constant_field():
    message = grib_message(simple_packed([], 0, ref=420.0, d=1, npts=NX * NY))
    field = grib.decode_indexed(message, _identity)
    assert field.data == bytes([42]) * (NX * NY)


def test_to_index_runs_once_per_packed_value_not_per_point():
    calls = []

    def counting(value: float) -> int:
        calls.append(value)
        return 1

    grib.decode_indexed(grib_message(simple_packed(FIELD, 8)), counting)
    assert len(calls) == 256
    calls.clear()
    grib.decode_indexed(grib_message(complex_packed(list(FIELD))), counting)
    assert len(calls) == max(FIELD) - min(FIELD) + 1


def test_north_first_scan_is_left_alone():
    message = grib_message(simple_packed(FIELD, 8), grid=grid_section(scan=0x00))
    assert _rows(grib.decode_indexed(message, _identity)) == SOUTH_FIRST


def test_boustrophedon_rows_are_straightened():
    snake = [row if r % 2 == 0 else row[::-1] for r, row in enumerate(SOUTH_FIRST)]
    flat = [v for row in snake for v in row]
    message = grib_message(simple_packed(flat, 8), grid=grid_section(scan=0x50))
    assert _rows(grib.decode_indexed(message, _identity)) == SOUTH_FIRST[::-1]


@pytest.mark.parametrize('order', [1, 2])
@pytest.mark.parametrize('sizes', [(3, 5, 4), (6,), (1, 2), (40,)])
def test_complex_packing_round_trips(order, sizes):
    message = grib_message(complex_packed(list(FIELD), order=order, sizes=sizes, missing=False))
    assert _rows(grib.decode_indexed(message, _identity)) == SOUTH_FIRST[::-1]


@pytest.mark.parametrize('order', [1, 2])
def test_complex_packing_with_missing_values(order):
    values: list[int | None] = list(FIELD)
    for hole in (0, 4, 5, 6, 7, 8, 20, 33, 34):
        values[hole] = None
    field = grib.decode_indexed(grib_message(complex_packed(values, order=order)), _identity)
    expected = [0 if v is None else v for v in values]
    assert _rows(field)[::-1] == [expected[r * NX : (r + 1) * NX] for r in range(NY)]


def test_complex_packing_whole_groups_missing_and_constant():
    values: list[int | None] = [None] * 8 + [50] * 12 + list(range(60, 75))
    field = grib.decode_indexed(grib_message(complex_packed(values, sizes=(4,))), _identity)
    assert list(b''.join(bytes(r) for r in _rows(field)[::-1])) == [0] * 8 + [50] * 12 + list(
        range(60, 75)
    )


def test_complex_packing_applies_scales_and_negative_differences():
    kelvin_hundredths = [27315 + ((n * 37) % 90 - 45) * 55 for n in range(NX * NY)]
    message = grib_message(complex_packed(list(kelvin_hundredths), ref=0.0, d=2))
    field = grib.decode_indexed(message, lambda kelvin: round(kelvin) - 200)
    expected = [round(v / 100) - 200 for v in kelvin_hundredths]
    assert _rows(field)[::-1] == [expected[r * NX : (r + 1) * NX] for r in range(NY)]


def test_split_messages_walks_a_multi_message_file():
    first = grib_message(simple_packed(FIELD, 8))
    second = grib_message(complex_packed(list(FIELD)), lead=3)
    parts = grib.split_messages(b'junk' + first + second)
    assert parts == [first, second]
    assert grib.decode_indexed(parts[1], _identity).forecast == timedelta(hours=3)


def test_split_messages_rejects_a_truncated_file():
    with pytest.raises(GribError, match='past the end'):
        grib.split_messages(grib_message(simple_packed(FIELD, 8))[:-10])


@pytest.mark.parametrize(
    ('message', 'match'),
    [
        (grib_message(simple_packed(FIELD, 8), edition=1), 'edition 1'),
        (grib_message(simple_packed(FIELD, 8), grid=grid_section(template=0)), 'grid template 3.0'),
        (grib_message(simple_packed(FIELD, 8), grid=grid_section(shape=2)), 'not a sphere'),
        (grib_message(simple_packed(FIELD, 8), grid=grid_section(scan=0xC0)), 'scan mode'),
        (grib_message(simple_packed(FIELD, 8), bitmap=0), 'bitmapped'),
        (grib_message(simple_packed(FIELD, 8), product_template=8), 'product template 4.8'),
        (grib_message(simple_packed(FIELD, 8), lead_unit=4), 'time unit 4'),
        (grib_message(complex_packed(list(FIELD), template=40)), 'template 5.40'),
        (grib_message(simple_packed(FIELD[:-3], 8)), 'does not match its grid'),
        (b'NOPE' + bytes(40), 'not a GRIB message'),
    ],
    ids=lambda value: value if isinstance(value, str) else '',
)
def test_unsupported_input_is_refused(message, match):
    with pytest.raises(GribError, match=match):
        grib.decode_indexed(message, _identity)


def test_multi_field_message_is_refused():
    message = grib_message(simple_packed(FIELD, 8))
    doubled = message[:-4] + section(7, bytes(35)) + b'7777'
    with pytest.raises(GribError, match='multi-field'):
        grib.sections(doubled)


def test_to_index_must_stay_inside_the_palette():
    with pytest.raises(GribError, match='expected 1..255'):
        grib.decode_indexed(grib_message(simple_packed(FIELD, 8)), lambda value: 0)
