"""Tests for the weather capture loop over a fake source driver.

The loop is the part every raster layer shares — due-gating, the off-grid
preflight, prune-before-fetch, the newest-first diff, the per-run cap, and
per-frame failure isolation — so it is pinned against a driver that never
touches the network.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from datetime import timedelta

import pytest
from PIL import Image

from tools import fetch_weather
from weather import archive, drivers
from weather.drivers import Tile
from weather.registry import RADAR, RasterLayer
from weather.source import NotPublished, SourceError

MINUTE = 60_000


class FakeDriver:
    """A driver serving a fixed frame list from memory."""

    lists_offline = False

    def __init__(
        self,
        frames: list[int],
        *,
        up: bool = True,
        failing: frozenset[int] = frozenset(),
        late: frozenset[int] = frozenset(),
        empty: frozenset[int] = frozenset(),
        list_error: bool = False,
        lists_offline: bool = False,
    ) -> None:
        self.lists_offline = lists_offline
        self.probed = 0
        self.frames = frames
        self.up = up
        self.failing = failing
        self.late = late
        self.empty = empty
        self.list_error = list_error
        self.listed = 0
        self.rendered: list[int] = []

    def reachable(self) -> bool:
        self.probed += 1
        return self.up

    def list_frames(self) -> list[int]:
        self.listed += 1
        if self.list_error:
            raise SourceError('catalog down')
        return list(self.frames)

    def render(self, frame_ms: int) -> Iterable[Tile]:
        self.rendered.append(frame_ms)
        if frame_ms in self.failing:
            raise SourceError('export failed')
        if frame_ms in self.late:
            raise NotPublished('cycle not published')
        if frame_ms in self.empty:
            return []
        return [(8, 40, 90, Image.new('RGBA', (256, 256), (9, 9, 9, 255)))]

    def close(self) -> None:
        raise AssertionError("an injected driver is the caller's to close")


@pytest.fixture
def archive_root(tmp_path, monkeypatch):
    monkeypatch.setenv('GPS_WEATHER_ARCHIVE_DIR', str(tmp_path))
    return tmp_path


def _stage(layer: RasterLayer, frame_ms: int) -> None:
    tile = Image.new('RGBA', (256, 256), (1, 1, 1, 255))
    archive.pack_frame(layer, frame_ms, [(8, 40, 90, tile)])


NOW = 1_000_000 * MINUTE
FRAMES = [NOW - 30 * MINUTE, NOW - 20 * MINUTE, NOW - 10 * MINUTE]


def test_captures_only_missing_frames_newest_first(archive_root):
    _stage(RADAR, FRAMES[1])
    driver = FakeDriver(FRAMES)
    assert fetch_weather.fetch_layer(RADAR, driver=driver, now_ms=NOW) == 2
    assert driver.rendered == [FRAMES[2], FRAMES[0]]
    assert archive.existing_frames(RADAR.id) == set(FRAMES)


def test_not_due_skips_without_touching_the_source(archive_root):
    _stage(RADAR, NOW - MINUTE)
    driver = FakeDriver([NOW])
    assert fetch_weather.fetch_layer(RADAR, driver=driver, now_ms=NOW) == 0
    assert driver.listed == 0


def test_force_polls_a_layer_that_is_not_due(archive_root):
    _stage(RADAR, NOW - MINUTE)
    driver = FakeDriver([NOW])
    assert fetch_weather.fetch_layer(RADAR, driver=driver, now_ms=NOW, force=True) == 1


def test_unreachable_is_a_noop_and_prunes_nothing(archive_root):
    ancient = NOW - archive.duration_ms(RADAR.retention + timedelta(days=1))
    _stage(RADAR, ancient)
    driver = FakeDriver(FRAMES, up=False)
    assert fetch_weather.fetch_layer(RADAR, driver=driver, now_ms=NOW) == 0
    assert driver.listed == 0
    assert archive.existing_frames(RADAR.id) == {ancient}


def test_prunes_expired_frames_before_capturing(archive_root):
    ancient = NOW - archive.duration_ms(RADAR.retention + timedelta(days=1))
    _stage(RADAR, ancient)
    fetch_weather.fetch_layer(RADAR, driver=FakeDriver(FRAMES), now_ms=NOW)
    assert archive.existing_frames(RADAR.id) == set(FRAMES)


def test_layer_cap_spreads_a_backfill_across_runs(archive_root):
    capped = replace(RADAR, frames_per_run=2)
    driver = FakeDriver(FRAMES)
    assert fetch_weather.fetch_layer(capped, driver=driver, now_ms=NOW) == 2
    assert driver.rendered == [FRAMES[2], FRAMES[1]]
    assert fetch_weather.fetch_layer(capped, driver=driver, now_ms=NOW, force=True) == 1
    assert archive.existing_frames(RADAR.id) == set(FRAMES)


def test_frame_budget_is_the_tighter_cap():
    capped = replace(RADAR, frames_per_run=5)
    assert fetch_weather.frame_budget(RADAR, None) is None
    assert fetch_weather.frame_budget(RADAR, 3) == 3
    assert fetch_weather.frame_budget(capped, None) == 5
    assert fetch_weather.frame_budget(capped, 9) == 5
    assert fetch_weather.frame_budget(capped, 1) == 1


def test_one_failed_frame_does_not_stop_the_run(archive_root):
    driver = FakeDriver(FRAMES, failing=frozenset({FRAMES[2]}))
    assert fetch_weather.fetch_layer(RADAR, driver=driver, now_ms=NOW) == 2
    assert archive.existing_frames(RADAR.id) == {FRAMES[0], FRAMES[1]}


def test_a_late_frame_is_skipped_without_reading_as_a_failure(archive_root, capsys):
    driver = FakeDriver(FRAMES, late=frozenset({FRAMES[2]}))
    assert fetch_weather.fetch_layer(RADAR, driver=driver, now_ms=NOW) == 2
    assert archive.existing_frames(RADAR.id) == {FRAMES[0], FRAMES[1]}
    out = capsys.readouterr().out
    assert f'frame {FRAMES[2]} not published yet' in out
    assert 'FAILED' not in out


def test_empty_frame_is_not_written(archive_root):
    driver = FakeDriver(FRAMES, empty=frozenset({FRAMES[0]}))
    assert fetch_weather.fetch_layer(RADAR, driver=driver, now_ms=NOW) == 2
    assert FRAMES[0] not in archive.existing_frames(RADAR.id)


def test_failed_enumeration_is_a_noop(archive_root):
    driver = FakeDriver(FRAMES, list_error=True)
    assert fetch_weather.fetch_layer(RADAR, driver=driver, now_ms=NOW) == 0
    assert driver.rendered == []


def test_open_driver_matches_the_source_spec():
    driver = drivers.open_driver(RADAR)
    try:
        assert isinstance(driver, drivers.ImageServerTimeDriver)
    finally:
        driver.close()


def test_open_driver_rejects_an_unknown_source():
    bogus = replace(RADAR, source=object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match='no driver'):
        drivers.open_driver(bogus)


def test_offline_listing_refills_a_hole_behind_a_current_archive(archive_root):
    """A backfillable source is gated on the diff, not on the newest frame."""
    _stage(RADAR, FRAMES[0])
    _stage(RADAR, NOW - MINUTE)  # current: a due-gate would skip this layer
    driver = FakeDriver([NOW - MINUTE, *FRAMES], lists_offline=True)
    assert fetch_weather.fetch_layer(RADAR, driver=driver, now_ms=NOW) == 2
    assert driver.rendered == [FRAMES[2], FRAMES[1]]


def test_offline_listing_with_nothing_missing_makes_no_request(archive_root):
    for frame in FRAMES:
        _stage(RADAR, frame)
    driver = FakeDriver(FRAMES, lists_offline=True)
    assert fetch_weather.fetch_layer(RADAR, driver=driver, now_ms=NOW) == 0
    assert driver.probed == 0
    assert driver.rendered == []
