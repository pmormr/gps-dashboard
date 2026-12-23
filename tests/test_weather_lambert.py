"""Tests for the spherical Lambert-conformal projection.

Pinned by the projection's defining properties rather than by copied
constants: the grid origin, the round trip, the straight central meridian,
and true scale on the standard parallel(s).
"""

from __future__ import annotations

import math

import pytest

from weather.lambert import LambertGrid, LambertProjection

#: The NWS CONUS 2.5 km grid's shape (tangent cone at 25°N).
TANGENT = LambertGrid(
    nx=2345,
    ny=1597,
    lat1=19.229,
    lon1=233.723448,
    lon_v=265.0,
    lat_in1=25.0,
    lat_in2=25.0,
    dx=2539.703,
    dy=2539.703,
    radius=6_371_200.0,
)

#: A secant cone (two standard parallels).
SECANT = LambertGrid(
    nx=400,
    ny=300,
    lat1=22.0,
    lon1=240.0,
    lon_v=262.5,
    lat_in1=33.0,
    lat_in2=45.0,
    dx=12_000.0,
    dy=12_000.0,
    radius=6_371_229.0,
)


@pytest.mark.parametrize('grid', [TANGENT, SECANT])
def test_origin_is_grid_point_zero(grid):
    i, j = LambertProjection(grid).ij(grid.lon1, grid.lat1)
    assert i == pytest.approx(0.0, abs=1e-6)
    assert j == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize('grid', [TANGENT, SECANT])
@pytest.mark.parametrize('point', [(0.0, 0.0), (17.25, 803.5), (399.0, 12.0), (250.5, 299.0)])
def test_round_trip(grid, point):
    proj = LambertProjection(grid)
    lon, lat = proj.lonlat(*point)
    assert -180 <= lon <= 180
    assert proj.ij(lon, lat) == pytest.approx(point, abs=1e-6)


@pytest.mark.parametrize('grid', [TANGENT, SECANT])
def test_longitude_sign_convention_does_not_matter(grid):
    proj = LambertProjection(grid)
    assert proj.ij(-105.0, 39.7) == pytest.approx(proj.ij(255.0, 39.7))


@pytest.mark.parametrize('grid', [TANGENT, SECANT])
def test_central_meridian_is_a_grid_column(grid):
    proj = LambertProjection(grid)
    columns = [proj.ij(grid.lon_v, lat)[0] for lat in (25.0, 35.0, 45.0)]
    assert columns[0] == pytest.approx(columns[1]) == pytest.approx(columns[2])
    rows = [proj.ij(grid.lon_v, lat)[1] for lat in (25.0, 35.0, 45.0)]
    assert rows[0] < rows[1] < rows[2]


@pytest.mark.parametrize(('grid', 'parallel'), [(TANGENT, 25.0), (SECANT, 33.0), (SECANT, 45.0)])
def test_scale_is_true_on_a_standard_parallel(grid, parallel):
    """A short arc along a standard parallel spans arc-length / dx columns."""
    proj = LambertProjection(grid)
    step = 0.01
    (i0, j0), (i1, j1) = proj.ij(grid.lon_v, parallel), proj.ij(grid.lon_v + step, parallel)
    arc = grid.radius * math.cos(math.radians(parallel)) * math.radians(step)
    assert math.hypot((i1 - i0) * grid.dx, (j1 - j0) * grid.dy) == pytest.approx(arc, rel=1e-6)


def test_scale_is_not_true_off_the_standard_parallel():
    proj = LambertProjection(TANGENT)
    step = 0.01
    (i0, j0), (i1, j1) = proj.ij(265.0, 45.0), proj.ij(265.0 + step, 45.0)
    arc = TANGENT.radius * math.cos(math.radians(45.0)) * math.radians(step)
    assert math.hypot((i1 - i0) * TANGENT.dx, (j1 - j0) * TANGENT.dy) > arc * 1.03
