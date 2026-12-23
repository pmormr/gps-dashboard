"""A small GRIB2 encoder for tests, written forward from the WMO templates.

Builds synthetic single-field messages on a Lambert grid — simple packing
(template 5.0) and complex packing with spatial differencing (5.3) — so the
reader and the drivers can be tested without megabyte fixtures. It shares the
*reading of the spec* with ``weather/grib.py``; ``tools/grib_validate.py`` is
the check against real messages.
"""

from __future__ import annotations

import struct
from datetime import UTC, datetime

NX, NY = 7, 5
REFERENCE = datetime(2026, 12, 23, 18, 0, 0, tzinfo=UTC)


def sign_magnitude(value: int, nbytes: int) -> bytes:
    """Encode a sign-and-magnitude integer."""
    top = 1 << (nbytes * 8 - 1)
    assert abs(value) < top
    return (abs(value) | (top if value < 0 else 0)).to_bytes(nbytes, 'big')


def pack_bits(fields: list[int], width: int) -> bytes:
    """Pack fixed-width fields big-endian, zero-padded to a whole byte."""
    if width == 0 or not fields:
        return b''
    word = 0
    for field in fields:
        assert 0 <= field < (1 << width)
        word = (word << width) | field
    pad = -len(fields) * width % 8
    return (word << pad).to_bytes((len(fields) * width + pad) // 8, 'big')


def section(number: int, body: bytes) -> bytes:
    return struct.pack('>IB', len(body) + 5, number) + body


def grid_section(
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
    body[33:37] = sign_magnitude(19_229_000, 4)
    body[37:41] = struct.pack('>I', 233_723_448)
    body[42:46] = sign_magnitude(25_000_000, 4)
    body[46:50] = struct.pack('>I', 265_000_000)
    body[50:58] = struct.pack('>II', 2_539_703, 2_539_703)
    body[59] = scan
    body[60:64] = sign_magnitude(25_000_000, 4)
    body[64:68] = sign_magnitude(25_000_000, 4)
    return section(3, bytes(body))


def grib_message(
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
            section(1, bytes(ident)),
            grid if grid is not None else grid_section(),
            section(4, bytes(product)),
            packing[0],
            section(6, bytes([bitmap])),
            packing[1],
            b'7777',
        ]
    )
    head = b'GRIB\x00\x00\x00' + bytes([edition]) + struct.pack('>Q', 16 + len(body))
    return head + body


def simple_packed(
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
    sec5 = (
        struct.pack('>IH', count, 0)
        + struct.pack('>f', ref)
        + sign_magnitude(e, 2)
        + sign_magnitude(d, 2)
    )
    return section(5, sec5 + bytes([nbits, 0])), section(7, pack_bits(raw, nbits))


def complex_packed(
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
        + sign_magnitude(e, 2)
        + sign_magnitude(d, 2)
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
        b''.join(sign_magnitude(v, extra) for v in present[:order])
        + sign_magnitude(minimum, extra)
        + pack_bits(refs, nbits)
        + pack_bits(widths, width_bits)
        + pack_bits(lengths, length_bits)
        + data
    )
    return section(5, sec5), section(7, sec7)
