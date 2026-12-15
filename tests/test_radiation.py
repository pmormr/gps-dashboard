"""Tests for the derived Geiger channels (``common/radiation.py``).

Covers the count-rate arithmetic, the None/invalid-window guards, and the
payload enricher the ingest uses.
"""

from __future__ import annotations

import pytest

from common.radiation import (
    J305_USV_H_PER_CPM,
    count_rate_cpm,
    dose_rate_usv_h,
    with_derived_dose,
)


def test_count_rate_scales_to_a_minute() -> None:
    """Counts normalise to a per-minute rate whatever the window length."""
    assert count_rate_cpm(20, 60.0) == pytest.approx(20.0)
    assert count_rate_cpm(5, 10.0) == pytest.approx(30.0)
    assert count_rate_cpm(0, 60.0) == 0.0


@pytest.mark.parametrize(
    ('counts', 'window_s'),
    [(None, 60.0), (10, None), (10, 0.0), (10, -5.0), (-1, 60.0)],
)
def test_count_rate_rejects_unusable_inputs(counts: float | None, window_s: float | None) -> None:
    """A missing input, a negative count, or a non-positive window yields None."""
    assert count_rate_cpm(counts, window_s) is None


def test_dose_rate_applies_the_tube_factor() -> None:
    """Dose rate is the count rate times the J305 factor; None passes through."""
    assert dose_rate_usv_h(25.0) == pytest.approx(25.0 * J305_USV_H_PER_CPM)
    assert dose_rate_usv_h(None) is None


def test_with_derived_dose_fills_both_channels() -> None:
    """The enricher adds cpm + usv_h and leaves the input payload untouched."""
    payload: dict[str, object] = {'counts': 12, 'window_s': 30.0}
    out = with_derived_dose(payload)

    assert out['cpm'] == pytest.approx(24.0)
    assert out['usv_h'] == pytest.approx(24.0 * J305_USV_H_PER_CPM)
    assert 'cpm' not in payload


def test_with_derived_dose_handles_missing_and_non_numeric() -> None:
    """Absent or non-numeric inputs derive None rather than raising."""
    assert with_derived_dose({'counts': 12})['cpm'] is None
    assert with_derived_dose({'counts': 'many', 'window_s': 60.0})['usv_h'] is None


def test_with_derived_dose_keeps_node_supplied_values() -> None:
    """A node that sends its own cpm wins over the local computation."""
    assert with_derived_dose({'counts': 12, 'window_s': 60.0, 'cpm': 99.0})['cpm'] == 99.0
