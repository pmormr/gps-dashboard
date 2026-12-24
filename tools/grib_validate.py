"""Check the pure-Python GRIB2 reader against live NWS messages.

The unit tests exercise the reader on synthetic messages built from the same
reading of the WMO templates, so they cannot catch a shared misreading. This
tool is the check against the real thing — run it online, on a laptop or the
Pi, after touching ``weather/grib.py``, ``weather/lambert.py`` or
``weather/valuetiles.py``:

* **rtma** — pulls the latest RTMA analysis's terrain-height and 2 m
  temperature messages (simple packing) by byte range. Georeferencing is
  checked against the file's own terrain: lake and sea surfaces are flat, so
  a grid shifted by even a few cells misses their known elevations. The
  temperature field is then rendered to a value-index tile pyramid, timed.
* **ndfd** — pulls the first messages of each file of the current NDFD
  temperature forecast (days 1–3 and days 4–7; complex packing, spatial
  differencing, missing values over open water, boustrophedon rows) and
  compares each against api.weather.gov's gridpoint forecast — the same
  grid, served independently — at five cities.

Usage::

    uv run tools/grib_validate.py            # both checks
    uv run tools/grib_validate.py rtma
    uv run tools/grib_validate.py ndfd --messages 4

Exits 0 when every check passes, 1 otherwise.
"""

from __future__ import annotations

import argparse
import struct
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx

from common.cli import run_cli
from weather import grib, valuetiles
from weather.lambert import LambertProjection
from weather.registry import RADAR, TEMPERATURE_SCALE, ValueScale

USER_AGENT = 'gps-dashboard grib validate (https://github.com/pmormr/gps-dashboard)'

RTMA_BUCKET = 'https://noaa-rtma-pds.s3.amazonaws.com'
NDFD_BASE = 'https://tgftp.nws.noaa.gov/SL.us008001/ST.opnl/DF.gr2/DC.ndfd/AR.conus'
NDFD_TEMP_URLS = (f'{NDFD_BASE}/VP.001-003/ds.temp.bin', f'{NDFD_BASE}/VP.004-007/ds.temp.bin')

#: Terrain height packed into a palette index: 20 m steps from −200 m.
HEIGHT_SCALE = ValueScale(unit='×20 m', offset=11, stops=((-10.0, (0, 0, 0)), (244.0, (0, 0, 0))))

#: ``(name, lon, lat, expected metres, tolerance)`` — flat water surfaces first.
LANDMARKS = (
    ('Lake Tahoe surface', -120.03, 39.10, 1897, 30),
    ('Salton Sea surface', -115.83, 33.30, -70, 30),
    ('Great Salt Lake surface', -112.50, 41.10, 1280, 30),
    ('Lake Superior surface', -87.00, 47.70, 183, 30),
    ('Pacific off Monterey', -122.50, 36.60, 0, 20),
    ('Denver', -104.99, 39.74, 1609, 100),
)

CITIES = (
    ('Denver', -104.99, 39.74),
    ('Chicago', -87.63, 41.88),
    ('Phoenix', -112.07, 33.45),
    ('Seattle', -122.33, 47.61),
    ('Miami', -80.19, 25.76),
)


def kelvin_to_index(kelvin: float) -> int:
    """A temperature in kelvin as its °F palette index."""
    return valuetiles.index_of(TEMPERATURE_SCALE, (kelvin - 273.15) * 9 / 5 + 32)


def height_to_index(metres: float) -> int:
    """A terrain height as its 20 m palette index."""
    return valuetiles.index_of(HEIGHT_SCALE, metres / 20)


def sample(field: grib.IndexedField, lon: float, lat: float) -> int:
    """The palette index of the grid cell nearest a lon/lat."""
    grid = field.grid
    i, j = LambertProjection(grid).ij(lon, lat)
    col, row = round(i), grid.ny - 1 - round(j)
    if not (0 <= col < grid.nx and 0 <= row < grid.ny):
        raise ValueError(f'({lon}, {lat}) is outside the grid')
    return field.data[row * grid.nx + col]


def time_pyramid(field: grib.IndexedField) -> tuple[float, int]:
    """Render a temperature field's z2–z6 pyramid over its whole grid.

    Returns:
        ``(seconds, tile count)``.
    """
    grid = field.grid
    proj = LambertProjection(grid)
    edge = [proj.lonlat(i, j) for i in (0, grid.nx / 2, grid.nx - 1) for j in (0, grid.ny - 1)]
    layer = replace(
        RADAR,
        id='grib-validate',
        lon_bounds=(min(p[0] for p in edge), max(p[0] for p in edge)),
        lat_bounds=(min(p[1] for p in edge), max(p[1] for p in edge)),
        min_zoom=2,
        max_zoom=6,
        scale=TEMPERATURE_SCALE,
    )
    start = time.perf_counter()
    tiles = sum(1 for _ in valuetiles.pyramid_tiles(field, layer))
    return time.perf_counter() - start, tiles


def latest_rtma(client: httpx.Client) -> tuple[str, str]:
    """Find the newest RTMA analysis the bucket holds.

    Returns:
        ``(file URL, index text)``.

    Raises:
        RuntimeError: Nothing in the last six hours (published ~45 min late).
    """
    now = datetime.now(UTC)
    for back in range(1, 7):
        hour = now - timedelta(hours=back)
        url = f'{RTMA_BUCKET}/rtma2p5.{hour:%Y%m%d}/rtma2p5.t{hour:%H}z.2dvaranl_ndfd.grb2_wexp'
        resp = client.get(f'{url}.idx')
        if resp.status_code == 200:
            return url, resp.text
    raise RuntimeError('no RTMA analysis found in the last six hours')


def fetch_range(client: httpx.Client, url: str, first: int, last: int | None) -> bytes:
    """GET one byte range of a file."""
    resp = client.get(url, headers={'Range': f'bytes={first}-{"" if last is None else last}'})
    resp.raise_for_status()
    return resp.content


def check_rtma(client: httpx.Client) -> bool:
    """Validate simple packing, georeferencing and the tile pyramid on RTMA."""
    url, index = latest_rtma(client)
    print(f'RTMA  {url.rsplit("/", 2)[-2]}/{url.rsplit("/", 1)[-1]}')
    ranges = grib.parse_index(index)
    ok = True

    terrain = grib.decode_indexed(fetch_range(client, url, *ranges['HGT:surface']), height_to_index)
    grid = terrain.grid
    print(f'  grid {grid.nx}×{grid.ny}, {grid.dx:.0f} m, sphere R={grid.radius:.0f} m')
    for name, lon, lat, expected, tolerance in LANDMARKS:
        metres = (sample(terrain, lon, lat) - HEIGHT_SCALE.offset) * 20
        good = abs(metres - expected) <= tolerance
        ok &= good
        print(
            f'  {"ok  " if good else "FAIL"} {name:26s} {metres:6d} m '
            f'(expect {expected} ±{tolerance})'
        )

    message = fetch_range(client, url, *ranges['TMP:2 m above ground'])
    start = time.perf_counter()
    temperature = grib.decode_indexed(message, kelvin_to_index)
    decoded = time.perf_counter()
    values = [index - TEMPERATURE_SCALE.offset for index in set(temperature.data)]
    complete = grib.NO_DATA not in temperature.data
    plausible = -60 < min(values) and max(values) < 135 and len(values) > 40
    ok &= complete and plausible
    print(
        f'  {"ok  " if complete and plausible else "FAIL"} 2 m temperature '
        f'{min(values)}…{max(values)} °F, {len(message) / 1e6:.2f} MB, valid '
        f'{temperature.valid_time:%Y-%m-%d %H:%MZ}'
    )
    print('  ' + '  '.join(f'{n} {sample(temperature, lon, lat) - 61}°F' for n, lon, lat in CITIES))

    seconds, tiles = time_pyramid(temperature)
    print(f'  decode {decoded - start:.2f} s, pyramid z2–z6 {seconds:.2f} s, {tiles} tiles')
    return ok


def remote_messages(client: httpx.Client, url: str, count: int) -> list[bytes]:
    """The first ``count`` messages of a remote GRIB2 file, by byte range.

    Each message's length is in its own 16-byte indicator, so the file is
    walked header by header instead of downloaded whole. A short WMO bulletin
    heading precedes each message on this server, hence the search.
    """
    messages: list[bytes] = []
    offset = 0
    for _ in range(count):
        head = fetch_range(client, url, offset, offset + 255)
        start = head.find(b'GRIB')
        if start < 0 or start + 16 > len(head):
            break
        total = struct.unpack('>Q', head[start + 8 : start + 16])[0]
        offset += start
        messages.append(fetch_range(client, url, offset, offset + total - 1))
        offset += total
    return messages


def gridpoint_temperatures(client: httpx.Client, lon: float, lat: float) -> dict[datetime, float]:
    """api.weather.gov's gridpoint temperature forecast at a point, °F by hour."""
    point = client.get(f'https://api.weather.gov/points/{lat},{lon}')
    point.raise_for_status()
    grid = client.get(point.json()['properties']['forecastGridData'])
    grid.raise_for_status()
    hourly: dict[datetime, float] = {}
    for entry in grid.json()['properties']['temperature']['values']:
        begins, _, duration = entry['validTime'].partition('/')
        hours = (
            int(duration.removeprefix('PT').removesuffix('H')) if duration.startswith('PT') else 1
        )
        for step in range(hours):
            when = datetime.fromisoformat(begins) + timedelta(hours=step)
            hourly[when] = entry['value'] * 9 / 5 + 32
    return hourly


def check_ndfd(client: httpx.Client, count: int) -> bool:
    """Validate every NDFD temperature file against api.weather.gov."""
    truths = {name: gridpoint_temperatures(client, lon, lat) for name, lon, lat in CITIES}
    ok = True
    for url in NDFD_TEMP_URLS:
        ok &= check_ndfd_file(client, url, count, truths)
    return ok


def check_ndfd_file(
    client: httpx.Client, url: str, count: int, truths: dict[str, dict[datetime, float]]
) -> bool:
    """Validate complex packing against api.weather.gov's gridpoint forecast.

    Args:
        client: The HTTP client.
        url: One NDFD temperature file.
        count: How many of its leading messages to decode.
        truths: Each city's gridpoint forecast, °F by hour.

    Returns:
        Whether every compared value agreed.
    """
    print(f'NDFD  {url.rsplit("/", 2)[-2]}/ds.temp.bin, first {count} message(s)')
    start = time.perf_counter()
    fields = [
        grib.decode_indexed(message, kelvin_to_index)
        for message in remote_messages(client, url, count)
    ]
    elapsed = time.perf_counter() - start
    if not fields:
        print('  FAIL no messages')
        return False
    grid = fields[0].grid
    missing = fields[0].data.count(grib.NO_DATA) / len(fields[0].data)
    print(
        f'  grid {grid.nx}×{grid.ny}, issued {fields[0].reference_time:%Y-%m-%d %H:%MZ}, '
        f'{missing:.0%} of the grid without values, '
        f'fetch + decode {elapsed / len(fields):.2f} s each'
    )
    ok = True
    for name, lon, lat in CITIES:
        truth = truths[name]
        cells = []
        for field in fields:
            ours = sample(field, lon, lat) - TEMPERATURE_SCALE.offset
            theirs = truth.get(field.valid_time)
            if theirs is None:
                cells.append(f'{field.valid_time:%d %HZ} {ours}°F (no ref)')
                continue
            good = abs(ours - theirs) <= 1.0
            ok &= good
            cells.append(
                f'{field.valid_time:%d %HZ} {ours}°F vs {theirs:.1f}{"" if good else " FAIL"}'
            )
        print(f'  {name:8s} ' + '  '.join(cells))
    seconds, tiles = time_pyramid(fields[0])
    print(f'  pyramid z2–z6 (coverage-weighted) {seconds:.2f} s, {tiles} tiles')
    return ok


def main() -> int:
    """CLI entrypoint: run the chosen checks, exit 0 only if all passed."""
    parser = argparse.ArgumentParser(description='Check the GRIB2 reader against live messages.')
    parser.add_argument(
        'check', nargs='?', choices=('rtma', 'ndfd', 'all'), default='all', help='Which check.'
    )
    parser.add_argument(
        '--messages', type=int, default=3, help='NDFD messages to decode (default 3).'
    )
    args = parser.parse_args()
    ok = True
    with httpx.Client(
        headers={'User-Agent': USER_AGENT}, timeout=120.0, follow_redirects=True
    ) as client:
        try:
            if args.check in ('rtma', 'all'):
                ok &= check_rtma(client)
            if args.check in ('ndfd', 'all'):
                ok &= check_ndfd(client, args.messages)
        except (httpx.HTTPError, RuntimeError, grib.GribError, KeyError) as exc:
            print(f'FAILED: {type(exc).__name__}: {exc}')
            return 1
    print('all checks passed' if ok else 'CHECKS FAILED')
    return 0 if ok else 1


if __name__ == '__main__':
    run_cli(main)
