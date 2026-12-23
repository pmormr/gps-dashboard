"""A pure-Python GRIB2 reader for the two packings the weather tier meets.

Just enough GRIB2 to turn one field into one byte per grid point, with no
GDAL / eccodes / numpy: a Lambert-conformal grid (template 3.30) carrying
either *simple packing* (template 5.0 — RTMA analyses) or *complex packing
with spatial differencing* (template 5.3 — NDFD forecasts, including primary
missing values and boustrophedon row order).

A field is decoded straight to palette indices through a caller-supplied
``to_index(value)``, which is called once per distinct *packed* value rather
than once per point — a 13-bit field has 8 192 of those against ~3.7 M points,
which is what keeps a frame at a couple of seconds on the Pi. Index 0 is
reserved for "no data".

Octet positions follow the WMO GRIB2 templates; integers that can be negative
are sign-and-magnitude, not two's complement.
"""

from __future__ import annotations

import math
import struct
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import accumulate

from weather.lambert import LambertGrid

#: Scan-mode flags (flag table 3.4).
_SCAN_NEGATIVE_I = 0x80
_SCAN_POSITIVE_J = 0x40
_SCAN_COLUMN_MAJOR = 0x20
_SCAN_BOUSTROPHEDON = 0x10

#: Radius of the spherical earth by shape-of-earth code (code table 3.2);
#: code 1 carries its own radius in the grid definition.
_SPHERE_RADIUS_M = {0: 6_367_470.0, 6: 6_371_229.0}

#: Seconds per unit of the forecast-time field (code table 4.4).
_TIME_UNIT_S = {0: 60, 1: 3600, 2: 86_400, 13: 1}

#: Palette index of a point with no data.
NO_DATA = 0


class GribError(ValueError):
    """The bytes are not a GRIB2 message this reader supports."""


@dataclass(frozen=True)
class IndexedField:
    """One decoded field, one palette index per grid point.

    Attributes:
        grid: The Lambert grid the field sits on.
        reference_time: The analysis / issuance time (UTC).
        forecast: Lead time from the reference to when the field is valid.
        data: ``nx * ny`` indices, row-major, **north row first**, west to
            east; :data:`NO_DATA` where the field has no value.
    """

    grid: LambertGrid
    reference_time: datetime
    forecast: timedelta
    data: bytes

    @property
    def valid_time(self) -> datetime:
        """When the field is true: reference time plus forecast lead."""
        return self.reference_time + self.forecast


def _signmag(raw: bytes) -> int:
    """Decode a GRIB sign-and-magnitude integer."""
    value = int.from_bytes(raw, 'big')
    top = 1 << (len(raw) * 8 - 1)
    return -(value & (top - 1)) if value & top else value


def iter_messages(data: bytes) -> Iterator[bytes]:
    """Walk a file of concatenated GRIB2 messages, one at a time.

    Anything between messages (the WMO bulletin headings some servers
    interleave) is skipped.

    Args:
        data: The file's bytes.

    Yields:
        Each message, ``GRIB`` … ``7777`` inclusive, in file order.

    Raises:
        GribError: A message header runs past the end of the data.
    """
    pos = 0
    while (start := data.find(b'GRIB', pos)) >= 0:
        if start + 16 > len(data):
            raise GribError('truncated GRIB2 indicator section')
        total = struct.unpack('>Q', data[start + 8 : start + 16])[0]
        if start + total > len(data):
            raise GribError('GRIB2 message runs past the end of the data')
        yield data[start : start + total]
        pos = start + total


def split_messages(data: bytes) -> list[bytes]:
    """Split a file of concatenated GRIB2 messages (see :func:`iter_messages`)."""
    return list(iter_messages(data))


def parse_index(text: str) -> dict[str, tuple[int, int | None]]:
    """Byte ranges of the messages named by a wgrib2 ``.idx`` sidecar.

    Args:
        text: The index — one ``n:offset:d=…:VAR:LEVEL:…`` line per message.

    Returns:
        ``"VAR:LEVEL"`` → ``(first byte, last byte)``; the last is None for
        the file's final message.
    """
    rows = [line.split(':') for line in text.splitlines() if line.count(':') >= 5]
    ranges: dict[str, tuple[int, int | None]] = {}
    for row, following in zip(rows, [*rows[1:], None], strict=True):
        end = int(following[1]) - 1 if following else None
        ranges[f'{row[3]}:{row[4]}'] = (int(row[1]), end)
    return ranges


def sections(message: bytes) -> dict[int, bytes]:
    """Split one GRIB2 message into its numbered sections.

    Args:
        message: One message (:func:`split_messages`).

    Returns:
        Section number → section bytes (length and number octets included).

    Raises:
        GribError: Not edition 2, truncated, or a multi-field message
            (repeated sections), which this reader does not handle.
    """
    if message[:4] != b'GRIB' or len(message) < 20:
        raise GribError('not a GRIB message')
    if message[7] != 2:
        raise GribError(f'GRIB edition {message[7]} is not supported')
    found: dict[int, bytes] = {}
    pos = 16
    while message[pos : pos + 4] != b'7777':
        if pos + 5 > len(message):
            raise GribError('GRIB2 message has no end marker')
        length, number = struct.unpack('>IB', message[pos : pos + 5])
        if length < 5 or pos + length > len(message):
            raise GribError(f'section {number} has a bad length')
        if number in found:
            raise GribError('multi-field GRIB2 messages are not supported')
        found[number] = message[pos : pos + length]
        pos += length
    missing = {1, 3, 4, 5, 7} - found.keys()
    if missing:
        raise GribError(f'GRIB2 message lacks section(s) {sorted(missing)}')
    return found


def parse_grid(sec3: bytes) -> tuple[LambertGrid, int]:
    """Read a Lambert-conformal grid definition (template 3.30).

    Args:
        sec3: The grid definition section.

    Returns:
        ``(grid, scan_mode)`` — the scan-mode flags say how the data section
        orders the points.

    Raises:
        GribError: Another grid template, or a non-spherical earth.
    """
    template = struct.unpack('>H', sec3[12:14])[0]
    if template != 30:
        raise GribError(f'grid template 3.{template} is not supported')
    shape = sec3[14]
    if shape == 1:
        radius = struct.unpack('>I', sec3[16:20])[0] / 10.0 ** sec3[15]
    elif shape in _SPHERE_RADIUS_M:
        radius = _SPHERE_RADIUS_M[shape]
    else:
        raise GribError(f'earth shape {shape} is not a sphere')
    nx, ny = struct.unpack('>II', sec3[30:38])
    grid = LambertGrid(
        nx=nx,
        ny=ny,
        lat1=_signmag(sec3[38:42]) / 1e6,
        lon1=struct.unpack('>I', sec3[42:46])[0] / 1e6,
        lon_v=struct.unpack('>I', sec3[51:55])[0] / 1e6,
        lat_in1=_signmag(sec3[65:69]) / 1e6,
        lat_in2=_signmag(sec3[69:73]) / 1e6,
        dx=struct.unpack('>I', sec3[55:59])[0] / 1e3,
        dy=struct.unpack('>I', sec3[59:63])[0] / 1e3,
        radius=radius,
    )
    return grid, sec3[64]


def reference_time(sec1: bytes) -> datetime:
    """The message's reference (analysis / issuance) time, UTC."""
    year, month, day, hour, minute, second = struct.unpack('>HBBBBB', sec1[12:19])
    return datetime(year, month, day, hour, minute, second, tzinfo=UTC)


def forecast_lead(sec4: bytes) -> timedelta:
    """The forecast lead time of a point-in-time product (templates 4.0–4.2).

    Args:
        sec4: The product definition section.

    Returns:
        The lead from the reference time to the valid time.

    Raises:
        GribError: A product template or time unit this reader does not know.
    """
    template = struct.unpack('>H', sec4[7:9])[0]
    if template > 2:
        raise GribError(f'product template 4.{template} is not supported')
    unit = sec4[17]
    if unit not in _TIME_UNIT_S:
        raise GribError(f'forecast time unit {unit} is not supported')
    return timedelta(seconds=struct.unpack('>I', sec4[18:22])[0] * _TIME_UNIT_S[unit])


def _index_table(
    low: int,
    high: int,
    reference: float,
    binary_scale: int,
    decimal_scale: int,
    to_index: Callable[[float], int],
) -> bytearray:
    """Palette index of every packed value in ``low..high``.

    The physical value of packed integer ``x`` is
    ``(reference + x * 2**binary_scale) / 10**decimal_scale``.
    """
    two_e, ten_d = 2.0**binary_scale, 10.0**decimal_scale
    table = bytearray(high - low + 1)
    for packed in range(low, high + 1):
        index = to_index((reference + packed * two_e) / ten_d)
        if not 1 <= index <= 255:
            raise GribError(f'to_index returned {index}; expected 1..255')
        table[packed - low] = index
    return table


def _unpack_simple(sec5: bytes, sec7: bytes, to_index: Callable[[float], int]) -> bytearray:
    """Unpack a simple-packed field (template 5.0) to palette indices.

    Fixed-width bit fields are pulled several at a time through one big
    integer per byte-aligned group, each looked up in a table of the index of
    every possible packed value.
    """
    npts: int = struct.unpack('>I', sec5[5:9])[0]
    reference = struct.unpack('>f', sec5[11:15])[0]
    binary_scale, decimal_scale = _signmag(sec5[15:17]), _signmag(sec5[17:19])
    nbits = sec5[19]
    if nbits == 0:
        return bytearray([to_index(reference / 10.0**decimal_scale)]) * npts
    if nbits > 16:
        raise GribError(f'{nbits}-bit simple packing is not supported')
    table = _index_table(0, (1 << nbits) - 1, reference, binary_scale, decimal_scale, to_index)
    payload = memoryview(sec7)[5:]
    group_bytes = nbits // math.gcd(nbits, 8)
    per_group = group_bytes * 8 // nbits
    if len(payload) * 8 < npts * nbits:
        raise GribError('data section is shorter than its point count')
    mask = (1 << nbits) - 1
    shifts = [nbits * (per_group - 1 - k) for k in range(per_group)]
    out = bytearray(npts)
    from_bytes = int.from_bytes
    full = npts // per_group
    pos = 0
    for group in range(full):
        word = from_bytes(payload[pos : pos + group_bytes], 'big')
        base = group * per_group
        for k, shift in enumerate(shifts):
            out[base + k] = table[(word >> shift) & mask]
        pos += group_bytes
    tail = npts - full * per_group
    if tail:
        word = from_bytes(bytes(payload[pos : pos + group_bytes]).ljust(group_bytes, b'\0'), 'big')
        for k in range(tail):
            out[full * per_group + k] = table[(word >> shifts[k]) & mask]
    return out


def _read_fields(buf: bytes, pos: int, count: int, width: int) -> tuple[list[int], int]:
    """Read ``count`` fixed-width big-endian bit fields starting at a byte.

    Returns:
        The fields and the byte position after them (the run is padded to a
        whole byte).
    """
    if width == 0:
        return [0] * count, pos
    nbytes = (count * width + 7) // 8
    word = int.from_bytes(buf[pos : pos + nbytes], 'big')
    pad = nbytes * 8 - count * width
    mask = (1 << width) - 1
    out: list[int] = []
    # Sliced in chunks so each shift works on a small integer.
    chunk = 4096
    for start in range(0, count, chunk):
        n = min(chunk, count - start)
        low_bits = (count - start - n) * width + pad
        part = (word >> low_bits) & ((1 << (n * width)) - 1)
        out.extend((part >> shift) & mask for shift in range((n - 1) * width, -1, -width))
    return out, pos + nbytes


def _unpack_complex(sec5: bytes, sec7: bytes, to_index: Callable[[float], int]) -> bytearray:
    """Unpack complex packing + spatial differencing (template 5.3) to indices.

    The field is stored as groups, each a reference plus fixed-width offsets;
    the grouped values are first or second differences of the field, undone by
    a running sum over the *present* points. With primary missing-value
    management, an all-ones offset (or an all-ones reference on a zero-width
    group) marks a point with no value.
    """
    npts: int = struct.unpack('>I', sec5[5:9])[0]
    reference = struct.unpack('>f', sec5[11:15])[0]
    binary_scale, decimal_scale = _signmag(sec5[15:17]), _signmag(sec5[17:19])
    nbits = sec5[19]
    missing_mode = sec5[22]
    ngroups = struct.unpack('>I', sec5[31:35])[0]
    width_ref, width_bits = sec5[35], sec5[36]
    length_ref = struct.unpack('>I', sec5[37:41])[0]
    length_step = sec5[41]
    last_length = struct.unpack('>I', sec5[42:46])[0]
    length_bits = sec5[46]
    order, extra = sec5[47], sec5[48]
    if missing_mode not in (0, 1):
        raise GribError('secondary missing values are not supported')
    if order not in (1, 2) or extra == 0:
        raise GribError(f'spatial differencing of order {order} is not supported')
    if ngroups == 0:
        raise GribError('complex-packed field has no groups')

    raw = bytes(memoryview(sec7)[5:])
    pos = 0
    initial = []
    for _ in range(order):
        initial.append(_signmag(raw[pos : pos + extra]))
        pos += extra
    minimum = _signmag(raw[pos : pos + extra])
    pos += extra
    refs, pos = _read_fields(raw, pos, ngroups, nbits)
    widths, pos = _read_fields(raw, pos, ngroups, width_bits)
    lengths, pos = _read_fields(raw, pos, ngroups, length_bits)
    lengths = [length_ref + step * length_step for step in lengths]
    lengths[-1] = last_length
    if sum(lengths) != npts:
        raise GribError('group lengths do not add up to the point count')

    missing_ref = (1 << nbits) - 1
    values: list[int | None] = []
    extend = values.extend
    from_bytes = int.from_bytes
    bitpos = pos * 8
    any_missing = False
    for group_ref, width, length in zip(refs, widths, lengths, strict=True):
        width += width_ref
        if width == 0:
            if missing_mode and group_ref == missing_ref:
                extend([None] * length)
                any_missing = True
            else:
                extend([group_ref] * length)
            continue
        nbit = length * width
        end = bitpos + nbit
        first, last = bitpos >> 3, (end + 7) >> 3
        word = (from_bytes(raw[first:last], 'big') >> (last * 8 - end)) & ((1 << nbit) - 1)
        mask = (1 << width) - 1
        offsets = [(word >> shift) & mask for shift in range(nbit - width, -1, -width)]
        if missing_mode and mask in offsets:
            any_missing = True
            extend(None if offset == mask else group_ref + offset for offset in offsets)
        else:
            extend(group_ref + offset for offset in offsets)
        bitpos = end

    present = [v for v in values if v is not None]
    if len(present) < order:
        raise GribError('complex-packed field has fewer values than its difference order')
    if order == 2:
        first_diffs = accumulate([initial[1] - initial[0], *(v + minimum for v in present[2:])])
        undone = list(accumulate([initial[0], *first_diffs]))
    else:
        undone = list(accumulate([initial[0], *(v + minimum for v in present[1:])]))

    low, high = min(undone), max(undone)
    table = _index_table(low, high, reference, binary_scale, decimal_scale, to_index)
    if not any_missing:
        return bytearray(table[v - low] for v in undone)
    restored = iter(undone)
    return bytearray(NO_DATA if v is None else table[next(restored) - low] for v in values)


def _north_up(data: bytearray, nx: int, ny: int, scan_mode: int) -> bytes:
    """Reorder a field from its scan order to north-row-first, west to east."""
    if scan_mode & (_SCAN_NEGATIVE_I | _SCAN_COLUMN_MAJOR):
        raise GribError(f'scan mode {scan_mode:#04x} is not supported')
    if scan_mode & _SCAN_BOUSTROPHEDON:
        for row in range(1, ny, 2):
            data[row * nx : (row + 1) * nx] = data[row * nx : (row + 1) * nx][::-1]
    if not scan_mode & _SCAN_POSITIVE_J:
        return bytes(data)
    return b''.join(bytes(data[row * nx : (row + 1) * nx]) for row in range(ny - 1, -1, -1))


def decode_indexed(message: bytes, to_index: Callable[[float], int]) -> IndexedField:
    """Decode one GRIB2 message to a palette index per grid point.

    Args:
        message: One message (:func:`split_messages`).
        to_index: Maps a physical value (in the field's own unit — kelvin for
            temperature) to a palette index in 1..255. Called once per
            distinct packed value.

    Returns:
        The field, north row first, :data:`NO_DATA` where it has no value.

    Raises:
        GribError: A grid, packing, bitmap or scan mode this reader does not
            support, or a malformed message.
    """
    parts = sections(message)
    bitmap = parts.get(6)
    if bitmap is not None and bitmap[5] != 255:
        raise GribError('bitmapped fields are not supported')
    grid, scan_mode = parse_grid(parts[3])
    template = struct.unpack('>H', parts[5][9:11])[0]
    if template == 0:
        data = _unpack_simple(parts[5], parts[7], to_index)
    elif template == 3:
        data = _unpack_complex(parts[5], parts[7], to_index)
    else:
        raise GribError(f'data representation template 5.{template} is not supported')
    if len(data) != grid.nx * grid.ny:
        raise GribError('field size does not match its grid')
    return IndexedField(
        grid=grid,
        reference_time=reference_time(parts[1]),
        forecast=forecast_lead(parts[4]),
        data=_north_up(data, grid.nx, grid.ny, scan_mode),
    )
