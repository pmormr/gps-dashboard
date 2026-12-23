"""Tests for the pure-Python GRIB2 reader, over synthetic messages.

A real RTMA / NDFD message is 1–6 MB, so the fixtures are built here by a
small encoder written from the WMO templates — forward (difference, group,
pack), where the reader works backward. That shares the *reading of the
spec* with the reader; ``tools/grib_validate.py`` is the check against real
messages.
"""

from __future__ import annotations

import struct
from datetime import UTC, datetime, timedelta

import pytest

from weather import grib
from weather.grib import GribError

NX, NY = 7, 5
REFERENCE = datetime(2026, 12, 23, 18, 0, 0, tzinfo=UTC)


def _sm(value: int, nbytes: int) -> bytes:
    """Encode a sign-and-magnitude integer."""
    top = 1 << (nbytes * 8 - 1)
    assert abs(value) < top
    return (abs(value) | (top if value < 0 else 0)).to_bytes(nbytes, 'big')


def _bits(fields: list[int], width: int) -> bytes:
    """Pack fixed-width fields big-endian, zero-padded to a whole byte."""
    if width == 0 or not fields:
        return b''
    word = 0
    for field in fields:
        assert 0 <= field < (1 << width)
        word = (word << width) | field
    pad = -len(fields) * width % 8
    return (word << pad).to_bytes((len(fields) * width + pad) // 8, 'big')


def _section(number: int, body: bytes) -> bytes:
    return struct.pack('>IB', len(body) + 5, number) + body


def _grid_section(
    *, nx: int = NX, ny: int = NY, scan: int = 0x40, template: int = 30, shape: int = 1
) -> bytes:
    body = bytearray(76)
    body[0] = 0
    body[1:5] = struct.pack('>I', nx * ny)
    body[7:9] = struct.pack('>H', template)
    body[9] = shape
    body[10] = 0
    body[11:15] = struct.pack('>I', 6_371_200)
    body[25:33] = struct.pack('>II', nx, ny)
    body[33:37] = _sm(19_229_000, 4)
    body[37:41] = struct.pack('>I', 233_723_448)
    body[42:46] = _sm(25_000_000, 4)
    body[46:50] = struct.pack('>I', 265_000_000)
    body[50:58] = struct.pack('>II', 2_539_703, 2_539_703)
    body[59] = scan
    body[60:64] = _sm(25_000_000, 4)
    body[64:68] = _sm(25_000_000, 4)
    return _section(3, bytes(body))


def _message(
    packing: tuple[bytes, bytes],
    *,
    grid: bytes | None = None,
    lead: int = 0,
    lead_unit: int = 1,
    product_template: int = 0,
    bitmap: int = 255,
    edition: int = 2,
) -> bytes:
    """Assemble one GRIB2 message around a (section 5, section 7) pair."""
    ident = bytearray(16)
    ident[7:14] = struct.pack(
        '>HBBBBB',
        REFERENCE.year,
        REFERENCE.month,
        REFERENCE.day,
        REFERENCE.hour,
        REFERENCE.minute,
        REFERENCE.second,
    )
    product = bytearray(29)
    product[2:4] = struct.pack('>H', product_template)
    product[12] = lead_unit
    product[13:17] = struct.pack('>I', lead)
    body = b''.join(
        [
            _section(1, bytes(ident)),
            grid if grid is not None else _grid_section(),
            _section(4, bytes(product)),
            packing[0],
            _section(6, bytes([bitmap])),
            packing[1],
            b'7777',
        ]
    )
    head = b'GRIB\x00\x00\x00' + bytes([edition]) + struct.pack('>Q', 16 + len(body))
    return head + body


def _simple(
    raw: list[int],
    nbits: int,
    *,
    ref: float = 0.0,
    e: int = 0,
    d: int = 0,
    npts: int | None = None,
) -> tuple[bytes, bytes]:
    """Simple packing (template 5.0) of already-packed integers."""
    count = len(raw) if npts is None else npts
    sec5 = struct.pack('>IH', count, 0) + struct.pack('>f', ref) + _sm(e, 2) + _sm(d, 2)
    return _section(5, sec5 + bytes([nbits, 0])), _section(7, _bits(raw, nbits))


def _complex(
    values: list[int | None],
    *,
    order: int = 2,
    sizes: tuple[int, ...] = (3, 5, 4),
    ref: float = 0.0,
    e: int = 0,
    d: int = 0,
    missing: bool = True,
    template: int = 3,
) -> tuple[bytes, bytes]:
    """Complex packing + spatial differencing (template 5.3).

    Differences the present values, subtracts the overall minimum, then cuts
    the result into groups of the cycling ``sizes`` — each a reference plus
    fixed-width offsets, with the all-ones offset reserved for "missing".
    """
    present = [v for v in values if v is not None]
    if order == 2:
        diffs = [present[n] - 2 * present[n - 1] + present[n - 2] for n in range(2, len(present))]
    else:
        diffs = [present[n] - present[n - 1] for n in range(1, len(present))]
    minimum = min(diffs, default=0)
    stored_present = iter([0] * order + [diff - minimum for diff in diffs])
    stored = [None if v is None else next(stored_present) for v in values]

    groups: list[list[int | None]] = []
    pos = 0
    while pos < len(stored):
        size = sizes[len(groups) % len(sizes)]
        groups.append(stored[pos : pos + size])
        pos += size
    nbits = max((v for v in stored if v is not None), default=0).bit_length() + 1
    refs: list[int] = []
    widths: list[int] = []
    payload: list[tuple[int, int]] = []
    for group in groups:
        held = [v for v in group if v is not None]
        if not held:
            refs.append((1 << nbits) - 1)
            widths.append(0)
            continue
        low = min(held)
        spread = max(held) - low
        width = (spread + 1).bit_length() if missing else spread.bit_length()
        if len(held) < len(group):
            width = max(width, 1)
        refs.append(low)
        widths.append(width)
        payload += [((1 << width) - 1 if v is None else v - low, width) for v in group]

    word = nbit = 0
    for value, width in payload:
        word = (word << width) | value
        nbit += width
    pad = -nbit % 8
    data = (word << pad).to_bytes((nbit + pad) // 8, 'big')

    length_ref = min(sizes)
    length_bits = (max(sizes) - length_ref).bit_length()
    lengths = [len(group) - length_ref for group in groups[:-1]] + [0]
    width_bits = max(widths).bit_length()
    extra = 3
    sec5 = (
        struct.pack('>IH', len(values), template)
        + struct.pack('>f', ref)
        + _sm(e, 2)
        + _sm(d, 2)
        + bytes([nbits, 0, 1, 1 if missing else 0])
        + bytes(8)
        + struct.pack('>I', len(groups))
        + bytes([0, width_bits])
        + struct.pack('>I', length_ref)
        + bytes([1])
        + struct.pack('>I', len(groups[-1]))
        + bytes([length_bits, order, extra])
    )
    sec7 = (
        b''.join(_sm(v, extra) for v in present[:order])
        + _sm(minimum, extra)
        + _bits(refs, nbits)
        + _bits(widths, width_bits)
        + _bits(lengths, length_bits)
        + data
    )
    return _section(5, sec5), _section(7, sec7)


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
    field = grib.decode_indexed(_message(_simple(FIELD, 8), lead=6), _identity)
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
    sec3 = bytearray(_grid_section(shape=6))
    sec3[38:42] = _sm(-12_500_000, 4)
    grid, _scan = grib.parse_grid(bytes(sec3))
    assert grid.radius == 6_371_229.0
    assert grid.lat1 == -12.5


@pytest.mark.parametrize('unit, expected', [(0, timedelta(minutes=90)), (2, timedelta(days=90))])
def test_forecast_lead_units(unit, expected):
    message = _message(_simple(FIELD, 8), lead=90, lead_unit=unit)
    assert grib.decode_indexed(message, _identity).forecast == expected


@pytest.mark.parametrize('nbits', [8, 9, 11, 13, 16])
def test_simple_packing_round_trips_and_lands_north_up(nbits):
    field = grib.decode_indexed(_message(_simple(FIELD, nbits)), _identity)
    assert _rows(field) == SOUTH_FIRST[::-1]


def test_simple_packing_applies_reference_and_scales():
    """value = (R + x · 2^E) / 10^D — here (5 + x/2) / 10."""
    raw = [n * 20 for n in range(1, NX * NY + 1)]
    field = grib.decode_indexed(_message(_simple(raw, 13, ref=5.0, e=-1, d=1)), _identity)
    expected = [round((5 + x / 2) / 10) for x in raw]
    assert _rows(field)[::-1] == [expected[r * NX : (r + 1) * NX] for r in range(NY)]


def test_zero_width_simple_packing_is_a_constant_field():
    message = _message(_simple([], 0, ref=420.0, d=1, npts=NX * NY))
    field = grib.decode_indexed(message, _identity)
    assert field.data == bytes([42]) * (NX * NY)


def test_to_index_runs_once_per_packed_value_not_per_point():
    calls = []

    def counting(value: float) -> int:
        calls.append(value)
        return 1

    grib.decode_indexed(_message(_simple(FIELD, 8)), counting)
    assert len(calls) == 256
    calls.clear()
    grib.decode_indexed(_message(_complex(list(FIELD))), counting)
    assert len(calls) == max(FIELD) - min(FIELD) + 1


def test_north_first_scan_is_left_alone():
    message = _message(_simple(FIELD, 8), grid=_grid_section(scan=0x00))
    assert _rows(grib.decode_indexed(message, _identity)) == SOUTH_FIRST


def test_boustrophedon_rows_are_straightened():
    snake = [row if r % 2 == 0 else row[::-1] for r, row in enumerate(SOUTH_FIRST)]
    flat = [v for row in snake for v in row]
    message = _message(_simple(flat, 8), grid=_grid_section(scan=0x50))
    assert _rows(grib.decode_indexed(message, _identity)) == SOUTH_FIRST[::-1]


@pytest.mark.parametrize('order', [1, 2])
@pytest.mark.parametrize('sizes', [(3, 5, 4), (6,), (1, 2), (40,)])
def test_complex_packing_round_trips(order, sizes):
    message = _message(_complex(list(FIELD), order=order, sizes=sizes, missing=False))
    assert _rows(grib.decode_indexed(message, _identity)) == SOUTH_FIRST[::-1]


@pytest.mark.parametrize('order', [1, 2])
def test_complex_packing_with_missing_values(order):
    values: list[int | None] = list(FIELD)
    for hole in (0, 4, 5, 6, 7, 8, 20, 33, 34):
        values[hole] = None
    field = grib.decode_indexed(_message(_complex(values, order=order)), _identity)
    expected = [0 if v is None else v for v in values]
    assert _rows(field)[::-1] == [expected[r * NX : (r + 1) * NX] for r in range(NY)]


def test_complex_packing_whole_groups_missing_and_constant():
    values: list[int | None] = [None] * 8 + [50] * 12 + list(range(60, 75))
    field = grib.decode_indexed(_message(_complex(values, sizes=(4,))), _identity)
    assert list(b''.join(bytes(r) for r in _rows(field)[::-1])) == [0] * 8 + [50] * 12 + list(
        range(60, 75)
    )


def test_complex_packing_applies_scales_and_negative_differences():
    kelvin_hundredths = [27315 + ((n * 37) % 90 - 45) * 55 for n in range(NX * NY)]
    message = _message(_complex(list(kelvin_hundredths), ref=0.0, d=2))
    field = grib.decode_indexed(message, lambda kelvin: round(kelvin) - 200)
    expected = [round(v / 100) - 200 for v in kelvin_hundredths]
    assert _rows(field)[::-1] == [expected[r * NX : (r + 1) * NX] for r in range(NY)]


def test_split_messages_walks_a_multi_message_file():
    first = _message(_simple(FIELD, 8))
    second = _message(_complex(list(FIELD)), lead=3)
    parts = grib.split_messages(b'junk' + first + second)
    assert parts == [first, second]
    assert grib.decode_indexed(parts[1], _identity).forecast == timedelta(hours=3)


def test_split_messages_rejects_a_truncated_file():
    with pytest.raises(GribError, match='past the end'):
        grib.split_messages(_message(_simple(FIELD, 8))[:-10])


@pytest.mark.parametrize(
    ('message', 'match'),
    [
        (_message(_simple(FIELD, 8), edition=1), 'edition 1'),
        (_message(_simple(FIELD, 8), grid=_grid_section(template=0)), 'grid template 3.0'),
        (_message(_simple(FIELD, 8), grid=_grid_section(shape=2)), 'not a sphere'),
        (_message(_simple(FIELD, 8), grid=_grid_section(scan=0xC0)), 'scan mode'),
        (_message(_simple(FIELD, 8), bitmap=0), 'bitmapped'),
        (_message(_simple(FIELD, 8), product_template=8), 'product template 4.8'),
        (_message(_simple(FIELD, 8), lead_unit=4), 'time unit 4'),
        (_message(_complex(list(FIELD), template=40)), 'template 5.40'),
        (_message(_simple(FIELD[:-3], 8)), 'does not match its grid'),
        (b'NOPE' + bytes(40), 'not a GRIB message'),
    ],
    ids=lambda value: value if isinstance(value, str) else '',
)
def test_unsupported_input_is_refused(message, match):
    with pytest.raises(GribError, match=match):
        grib.decode_indexed(message, _identity)


def test_multi_field_message_is_refused():
    message = _message(_simple(FIELD, 8))
    doubled = message[:-4] + _section(7, bytes(35)) + b'7777'
    with pytest.raises(GribError, match='multi-field'):
        grib.sections(doubled)


def test_to_index_must_stay_inside_the_palette():
    with pytest.raises(GribError, match='expected 1..255'):
        grib.decode_indexed(_message(_simple(FIELD, 8)), lambda value: 0)
