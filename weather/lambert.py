"""Spherical Lambert-conformal projection onto a model grid's ``i``/``j``.

The NWS analysis and forecast grids (RTMA, NDFD) are Lambert-conformal on a
sphere. Pure, clockless, table-testable: this maps lon/lat to fractional grid
positions (and back, for checks) so a grid can be resampled onto Web Mercator.
"""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class LambertGrid:
    """A Lambert-conformal grid definition (GRIB2 grid template 3.30).

    Grid point ``(0, 0)`` is the first point of the grid as defined — its
    southwest corner for the ``+i``/``+j`` scans this pipeline accepts — with
    ``i`` increasing east and ``j`` increasing north.

    Attributes:
        nx: Columns.
        ny: Rows.
        lat1: Latitude of grid point ``(0, 0)``, degrees.
        lon1: Longitude of grid point ``(0, 0)``, degrees east (0–360).
        lon_v: The meridian parallel to the grid's ``j`` axis, degrees east.
        lat_in1: First standard parallel, degrees.
        lat_in2: Second standard parallel, degrees.
        dx: Column spacing in metres (at the standard parallels).
        dy: Row spacing in metres.
        radius: Radius of the spherical earth, metres.
    """

    nx: int
    ny: int
    lat1: float
    lon1: float
    lon_v: float
    lat_in1: float
    lat_in2: float
    dx: float
    dy: float
    radius: float


class LambertProjection:
    """Forward and inverse projection between lon/lat and a grid's ``i``/``j``."""

    def __init__(self, grid: LambertGrid) -> None:
        """Precompute the cone constants and the grid origin.

        Args:
            grid: The grid definition.
        """
        self.grid = grid
        p1, p2 = math.radians(grid.lat_in1), math.radians(grid.lat_in2)
        if abs(p1 - p2) < 1e-9:
            self._n = math.sin(p1)
        else:
            self._n = math.log(math.cos(p1) / math.cos(p2)) / math.log(
                math.tan(math.pi / 4 + p2 / 2) / math.tan(math.pi / 4 + p1 / 2)
            )
        self._f = math.cos(p1) * math.tan(math.pi / 4 + p1 / 2) ** self._n / self._n
        self._x0, self._y0 = self._xy(grid.lon1, grid.lat1)

    def _xy(self, lon: float, lat: float) -> tuple[float, float]:
        """Project lon/lat to plane metres (origin at the cone's apex)."""
        rho = self.grid.radius * self._f / math.tan(math.pi / 4 + math.radians(lat) / 2) ** self._n
        theta = self._n * math.radians((lon - self.grid.lon_v + 180) % 360 - 180)
        return rho * math.sin(theta), -rho * math.cos(theta)

    def ij(self, lon: float, lat: float) -> tuple[float, float]:
        """Fractional grid column/row of a lon/lat.

        Args:
            lon: Longitude in degrees (either sign convention).
            lat: Latitude in degrees.

        Returns:
            ``(i, j)`` — ``j`` counted from the grid's southern row.
        """
        x, y = self._xy(lon, lat)
        return (x - self._x0) / self.grid.dx, (y - self._y0) / self.grid.dy

    def lonlat(self, i: float, j: float) -> tuple[float, float]:
        """Lon/lat of a fractional grid position (the inverse of :meth:`ij`).

        Args:
            i: Grid column.
            j: Grid row, from the south.

        Returns:
            ``(lon, lat)`` in degrees, longitude in −180…180.
        """
        x = self._x0 + i * self.grid.dx
        y = self._y0 + j * self.grid.dy
        rho = math.copysign(math.hypot(x, y), self._n)
        theta = math.atan2(x, -y)
        lat = math.degrees(2 * math.atan((self.grid.radius * self._f / rho) ** (1 / self._n))) - 90
        lon = self.grid.lon_v + math.degrees(theta / self._n)
        return (lon + 180) % 360 - 180, lat
