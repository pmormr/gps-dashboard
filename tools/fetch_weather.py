"""Capture every registered weather layer into the local archive.

Timer-driven oneshot (``deploy/weather-fetch.timer``), the ``gps-db-backup`` /
``gps-drone-sync`` shape. Each run, per raster layer:

1. Skips the layer when there is nothing to fetch: its next frame cannot
   exist upstream yet (newest on disk + cadence + publish lag), or — for a
   source whose frames are enumerable and stay available — nothing inside
   retention is missing. The timer ticks at the fastest layer's pace.
2. Preflights the upstream; unreachable (off-grid) is a clean no-op, exit 0 —
   only *filling* the archive needs a link.
3. Prunes frames past the retention window *before* fetching, so a full disk
   can't wedge capture. (Off-grid nothing is pruned: the last frames stay.)
4. Enumerates upstream frames, diffs against the on-disk archive, and captures
   the missing ones newest first, up to the layer's per-run cap: the source
   driver renders a sparse tile pyramid → one per-frame PMTiles archive
   (written atomically).

Dedup by frame key makes a tick that finds nothing new a no-op. The archive is
ephemeral and rebuild-worthless — deliberately outside the DB backup path.
"""

from __future__ import annotations

import argparse
import sqlite3
from datetime import UTC, datetime

import httpx

from common.cli import run_cli
from weather import alerts, archive, registry, valuetiles, vector
from weather.drivers import FrameDriver, IssuanceSource, open_driver, open_issuance
from weather.registry import (
    RASTER_LAYERS,
    VECTOR_LAYERS,
    GribIssuance,
    RasterLayer,
    VectorLayer,
)
from weather.source import NotPublished, SourceError


def _now_ms() -> int:
    """Current time in epoch-ms (PPS-disciplined wall clock on the Pi)."""
    return int(datetime.now(UTC).timestamp() * 1000)


def frame_budget(layer: RasterLayer, limit: int | None) -> int | None:
    """Frames one run may capture: the tighter of the CLI and layer caps.

    Args:
        layer: The layer (its ``frames_per_run`` cap, if any).
        limit: The CLI ``--limit``, if given.

    Returns:
        The cap, or None when neither applies.
    """
    caps = [c for c in (limit, layer.frames_per_run) if c is not None]
    return min(caps) if caps else None


def fetch_layer(
    layer: RasterLayer,
    *,
    limit: int | None = None,
    force: bool = False,
    driver: FrameDriver | None = None,
    now_ms: int | None = None,
) -> int:
    """Capture the missing frames for one layer, newest first.

    Args:
        layer: The raster layer to capture.
        limit: Cap on frames captured this run; None = the layer's own cap.
        force: Poll even when the layer's next frame is not due yet.
        driver: The source driver (tests inject a fake); default: the driver
            for the layer's source spec, closed on return.
        now_ms: Current time in epoch-ms (injected for tests).

    Returns:
        The number of frames captured.
    """
    now = _now_ms() if now_ms is None else now_ms
    have = archive.existing_frames(layer.id)
    owned = driver is None
    source = driver if driver is not None else open_driver(layer)
    try:
        # A source that lists its frames offline is gated on the diff itself —
        # which also finds holes to refill; any other is gated on whether its
        # next frame can exist yet. Either way an idle tick makes no request.
        offline: list[int] | None = source.list_frames() if source.lists_offline else None
        if offline is not None:
            if not any(f not in have for f in offline):
                print(f'[{layer.id}] up to date — skipped')
                return 0
        elif not force and not archive.is_due(layer, have, now):
            print(f'[{layer.id}] next frame not due — skipped')
            return 0
        if not source.reachable():
            print(f'[{layer.id}] upstream unreachable — no-op (off-grid)')
            return 0
        pruned = archive.prune(layer, now)
        if pruned:
            print(f'[{layer.id}] pruned {len(pruned)} expired frame(s)')
            have -= set(pruned)
        try:
            available = offline if offline is not None else source.list_frames()
        except SourceError as exc:
            print(f'[{layer.id}] enumeration FAILED: {exc}')
            return 0
        missing = [f for f in sorted(available, reverse=True) if f not in have]
        budget = frame_budget(layer, limit)
        todo = missing if budget is None else missing[:budget]
        print(
            f'[{layer.id}] upstream={len(available)} on-disk={len(have)} '
            f'missing={len(missing)} to-capture={len(todo)}'
        )
        captured = 0
        for frame_ms in todo:
            try:
                n = archive.pack_frame(layer, frame_ms, source.render(frame_ms))
            except NotPublished:
                print(f'[{layer.id}] frame {frame_ms} not published yet')
                continue
            except (SourceError, OSError) as exc:
                print(f'[{layer.id}] frame {frame_ms} FAILED: {exc}')
                continue
            if n == 0 and not layer.keep_empty:
                print(f'[{layer.id}] frame {frame_ms} empty — skipped')
                continue
            captured += 1
            print(f'[{layer.id}] captured frame {frame_ms}: {n} tiles')
        print(f'[{layer.id}] done — captured {captured}/{len(todo)}')
        return captured
    finally:
        if owned:
            source.close()


def fetch_issuance(
    layer: RasterLayer,
    *,
    force: bool = False,
    source: IssuanceSource | None = None,
    now_ms: int | None = None,
) -> int:
    """Bring a forecast layer up to the latest issuance.

    Looks for a new issuance at most every ``poll_every`` (a ``HEAD`` per
    file), and only when a file changed downloads them all and rewrites every
    frame — keyed by valid time, the first file to carry one winning — then
    drops the frames the new issuance no longer carries and those whose valid
    time is past the layer's retention. A failed attempt still counts as a
    check, so a persistently bad file costs one download per ``poll_every``,
    not one per tick.

    Args:
        layer: A layer on a :class:`~weather.registry.GribIssuance` source.
        force: Check now, and re-render even an unchanged issuance.
        source: The issuance reader (tests inject a fake); default: the
            layer's own, closed on return.
        now_ms: Current time in epoch-ms (injected for tests).

    Returns:
        The number of frames written.
    """
    spec = layer.source
    if not isinstance(spec, GribIssuance):
        raise TypeError(f'layer {layer.id} is not an issuance layer')
    now = _now_ms() if now_ms is None else now_ms
    state = archive.read_issuance_state(layer.id)
    checked = state.get('checked_ms')
    if (
        not force
        and isinstance(checked, int)
        and now - checked < archive.duration_ms(spec.poll_every)
    ):
        print(f'[{layer.id}] next issuance check not due — skipped')
        return 0
    owned = source is None
    reader = source if source is not None else open_issuance(layer)
    try:
        try:
            modified = reader.last_modified()
        except SourceError as exc:
            print(f'[{layer.id}] upstream unreachable — no-op (off-grid): {exc}')
            return 0
        if not force and modified == state.get('last_modified'):
            archive.write_issuance_state(layer.id, {**state, 'checked_ms': now})
            print(f'[{layer.id}] issuance unchanged ({modified})')
            return 0
        written: list[int] = []
        reference_ms: int | None = None
        try:
            for field in reader.fields():
                frame_ms = round(field.valid_time.timestamp() * 1000)
                if frame_ms in written:
                    continue
                archive.pack_frame(layer, frame_ms, valuetiles.pyramid_tiles(field, layer))
                written.append(frame_ms)
                reference_ms = round(field.reference_time.timestamp() * 1000)
        except (SourceError, OSError) as exc:
            archive.write_issuance_state(layer.id, {**state, 'checked_ms': now})
            print(f'[{layer.id}] issuance FAILED after {len(written)} frame(s): {exc}')
            return len(written)
        on_disk = archive.existing_frames(layer.id)
        superseded = archive.select_superseded(on_disk, written)
        for key in superseded:
            registry.frame_path(layer.id, key).unlink(missing_ok=True)
        pruned = archive.prune(layer, now)
        archive.write_issuance_state(
            layer.id,
            {
                'checked_ms': now,
                'last_modified': modified,
                'reference_ms': reference_ms,
                'frames': len(written),
            },
        )
        print(
            f'[{layer.id}] issuance {modified}: wrote {len(written)} frame(s), '
            f'dropped {len(superseded)} superseded + {len(pruned)} past'
        )
        return len(written)
    finally:
        if owned:
            reader.close()


def fetch_vector(layer: VectorLayer) -> int:
    """Fetch one vector layer: overwrite its snapshot, fold it into its history.

    A network failure is an off-grid no-op (like the raster preflight): the last
    stored snapshot stays and the run moves on. A history-store failure costs
    that fetch's history, never the snapshot.

    Args:
        layer: The vector layer to capture.

    Returns:
        The feature count stored, or 0 on an offline/failed fetch.
    """
    try:
        data = vector.fetch(layer)
        n = vector.store(layer, data)
    except (httpx.HTTPError, OSError) as exc:
        print(f'[{layer.id}] fetch failed (off-grid?): {exc}')
        return 0
    print(f'[{layer.id}] stored {n} features')
    if layer.history is not None:
        try:
            result = alerts.ingest(layer, data, _now_ms())
        except (sqlite3.Error, OSError) as exc:
            print(f'[{layer.id}] history ingest FAILED: {exc}')
        else:
            print(
                f'[{layer.id}] history: +{result.added} new, {result.removed} left the feed, '
                f'{result.pruned} pruned'
            )
    return n


def main() -> int:
    """CLI entrypoint for the weather-fetch oneshot (all layers, or one by id)."""
    all_ids = sorted({*RASTER_LAYERS, *VECTOR_LAYERS})
    parser = argparse.ArgumentParser(
        description='Capture weather layers into the local archive (all layers by default).'
    )
    parser.add_argument(
        '--layer',
        default=None,
        choices=all_ids,
        help='Capture only this layer (default: every registered layer).',
    )
    parser.add_argument(
        '--limit',
        type=int,
        default=None,
        help='Max raster frames to capture this run, newest first (default: the layer cap).',
    )
    parser.add_argument(
        '--force',
        action='store_true',
        help="Poll a raster layer even when its next frame isn't due yet.",
    )
    args = parser.parse_args()
    targets = [args.layer] if args.layer else all_ids
    for layer_id in targets:
        if layer_id in RASTER_LAYERS:
            layer = RASTER_LAYERS[layer_id]
            if isinstance(layer.source, GribIssuance):
                fetch_issuance(layer, force=args.force)
            else:
                fetch_layer(layer, limit=args.limit, force=args.force)
        else:
            fetch_vector(VECTOR_LAYERS[layer_id])
    return 0


if __name__ == '__main__':
    run_cli(main)
