"""Latest-fix snapshot — stamp *where* onto a row at the moment something happened.

Anything that records an event against the van's position (a radio capture, a
voice memo) reads the newest raw ``gps_points`` row and copies its position
onto its own row. The raw tier is the source: it is the true latest fix,
where the processed tier lags behind an open stop or segment.

A fix older than :data:`SNAP_MAX_AGE_SECONDS` is not a position for *now* —
the logger has stalled or the receiver has lost the sky — so a stale or absent
fix yields :data:`NO_FIX` and the caller stores NULLs. The event's row still
records its time.
"""

from __future__ import annotations

from dataclasses import dataclass
from sqlite3 import Connection

from common.timefmt import age_seconds

#: A fix older than this is not stamped onto an event.
SNAP_MAX_AGE_SECONDS = 300


@dataclass(frozen=True, slots=True)
class FixSnap:
    """The van's position and motion at one instant.

    Attributes:
        lat: Latitude in degrees, or None with no usable fix.
        lon: Longitude in degrees, or None with no usable fix.
        heading: Course over ground in degrees true (gpsd ``track``), or None.
            Doppler-derived, so it is noise while parked.
        speed: Ground speed in m/s, or None.
    """

    lat: float | None
    lon: float | None
    heading: float | None
    speed: float | None


#: The snapshot for "no usable fix".
NO_FIX = FixSnap(lat=None, lon=None, heading=None, speed=None)


def _opt_float(value: float | None) -> float | None:
    """Coerce a nullable SQLite REAL (which may read back as an int) to ``float | None``."""
    return None if value is None else float(value)


def snap_latest_fix(conn: Connection, max_age_s: float = SNAP_MAX_AGE_SECONDS) -> FixSnap:
    """Read the newest raw fix, or :data:`NO_FIX` when it is stale or absent.

    Args:
        conn: Open DB connection with ``sqlite3.Row`` rows.
        max_age_s: Oldest fix, in seconds, still treated as the current position.

    Returns:
        The latest fix's position and motion, or :data:`NO_FIX`.
    """
    row = conn.execute(
        'SELECT timestamp, lat, lon, track, speed FROM gps_points ORDER BY id DESC LIMIT 1'
    ).fetchone()
    if row is None or age_seconds(str(row['timestamp'])) > max_age_s:
        return NO_FIX
    return FixSnap(
        lat=_opt_float(row['lat']),
        lon=_opt_float(row['lon']),
        heading=_opt_float(row['track']),
        speed=_opt_float(row['speed']),
    )
