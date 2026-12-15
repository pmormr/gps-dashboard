"""Derived count-rate and dose-rate channels for the Geiger counter stream.

The rear node's GGreg20_V3 (a J305 Geiger–Müller tube) reports raw tube pulses:
``counts`` registered over a ``window_s``-second window. These helpers derive
the two channels people actually read — counts per minute and an approximate
ambient dose rate — so the conversion has one implementation and the firmware
stays a pulse counter.

Pure math, no I/O. The MQTT ingest (``mqttbus/ingest.py``) enriches geiger
payloads through :func:`with_derived_dose` before insert.

The dose figure is **uncalibrated**: :data:`J305_USV_H_PER_CPM` is the tube
manufacturer's factor as quoted in the module datasheet
(``reference/GGreg20_V3-Datasheet-ENG-2026.txt``), which also notes ±20 %
tube-to-tube variance and a plausible factor range of 0.0054–0.0092. The stored
``cpm`` is exact, and ``usv_h`` is linear in it, so a later calibration is a
single ``UPDATE`` over ``geiger_readings``.
"""

from __future__ import annotations

#: µSv/h per count-per-minute for the J305 tube (module datasheet value).
J305_USV_H_PER_CPM = 0.0092


def count_rate_cpm(counts: float | None, window_s: float | None) -> float | None:
    """Convert a pulse count over a window to counts per minute.

    Args:
        counts: Pulses registered in the window.
        window_s: Window length in seconds.

    Returns:
        Counts per minute, or None when an input is missing, the count is
        negative, or the window is not positive.
    """
    if counts is None or window_s is None or counts < 0 or window_s <= 0:
        return None
    return counts * 60.0 / window_s


def dose_rate_usv_h(cpm: float | None) -> float | None:
    """Convert a J305 count rate to an approximate ambient dose rate.

    Args:
        cpm: Counts per minute.

    Returns:
        Dose rate in µSv/h, or None when the count rate is missing.
    """
    if cpm is None:
        return None
    return cpm * J305_USV_H_PER_CPM


def with_derived_dose(payload: dict[str, object]) -> dict[str, object]:
    """Return a geiger payload copy with ``cpm`` and ``usv_h`` added.

    Node-supplied values for the derived keys, if ever present, win over the
    local computation; inputs that are missing or non-numeric yield None
    (stored as NULL, matching every other absent metric).

    Args:
        payload: Decoded geiger reading JSON (not mutated).

    Returns:
        A shallow copy with the derived keys filled in.
    """
    counts = payload.get('counts')
    window_s = payload.get('window_s')
    if not isinstance(counts, int | float) or not isinstance(window_s, int | float):
        counts, window_s = None, None
    cpm = count_rate_cpm(counts, window_s)
    out = dict(payload)
    out.setdefault('cpm', cpm)
    out.setdefault('usv_h', dose_rate_usv_h(cpm))
    return out
