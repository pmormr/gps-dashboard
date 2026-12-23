"""Source drivers — one per source-spec kind, behind one protocol.

The fetcher's capture loop (prune → diff → capture → pack) is the same for
every raster layer; what differs is how a source enumerates its frames and
turns one into pyramid tiles. A driver owns exactly that, so a new upstream
kind is a source spec in ``weather/registry.py`` plus a driver here.

Every upstream failure surfaces as :class:`~weather.source.SourceError`, so the
capture loop has one thing to catch.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol

import httpx
from PIL import Image

from weather import mosaic
from weather.registry import ArcGisLatest, ImageServerTime, RasterLayer
from weather.source import ArcGisLatestClient, ImageServerClient, SourceError

#: One pyramid tile: ``(z, x, y, image)``.
Tile = tuple[int, int, int, Image.Image]


class FrameDriver(Protocol):
    """What the capture loop needs from a source."""

    def reachable(self) -> bool:
        """Whether the upstream answers (the off-grid preflight)."""
        ...

    def list_frames(self) -> list[int]:
        """Frame keys (epoch-ms) the upstream offers now, newest first.

        Raises:
            SourceError: The upstream could not be enumerated.
        """
        ...

    def render(self, frame_ms: int) -> Iterable[Tile]:
        """Fetch one frame and yield its sparse tile pyramid.

        Raises:
            SourceError: The frame could not be fetched or decoded.
        """
        ...

    def close(self) -> None:
        """Release the driver's connections."""
        ...


class ImageServerTimeDriver:
    """Driver for :class:`~weather.registry.ImageServerTime` (radar).

    Each frame is the native-zoom master fetched as abutting export strips,
    then sliced into the pyramid (``weather/mosaic.py``).
    """

    def __init__(self, layer: RasterLayer, source: ImageServerTime) -> None:
        """Bind the driver to a layer and derive its master grid.

        Args:
            layer: The layer being captured (bbox + zoom range).
            source: The layer's source spec.
        """
        self._layer = layer
        self._source = source
        self._grid = mosaic.master_grid(layer)
        self._specs = mosaic.strip_specs(self._grid, source.export_max_h)
        self._client = ImageServerClient(source.service_url)

    def reachable(self) -> bool:
        """Whether the ImageServer answers its metadata endpoint."""
        return self._client.reachable()

    def list_frames(self) -> list[int]:
        """Enumerate the subset's ``idp_validtime`` instants, newest first."""
        try:
            return self._client.list_frames(self._source.subset)
        except httpx.HTTPError as exc:
            raise SourceError(f'catalog query failed: {exc}') from exc

    def render(self, frame_ms: int) -> Iterable[Tile]:
        """Export the frame's strips, assemble the master, slice the pyramid."""
        try:
            strips = [self._client.export(spec.bbox, spec.size, frame_ms) for spec in self._specs]
        except httpx.HTTPError as exc:
            raise SourceError(f'export failed: {exc}') from exc
        master = mosaic.assemble_master(self._grid, self._specs, strips)
        return mosaic.pyramid_tiles(master, self._grid, self._layer)

    def close(self) -> None:
        """Close the ImageServer connection pool."""
        self._client.close()


class ArcGisLatestDriver:
    """Driver for :class:`~weather.registry.ArcGisLatest` (rain totals, snow depth).

    The service offers only its newest product, so there is usually exactly
    one frame to list. The export takes no time: the catalog is read again
    after it, and the frame is refused if the product was replaced while the
    blocks were being fetched (the image would be the newer product under the
    older key, or a mix of both).
    """

    def __init__(self, layer: RasterLayer, source: ArcGisLatest) -> None:
        """Bind the driver to a layer and derive its master grid.

        Args:
            layer: The layer being captured (bbox + zoom range).
            source: The layer's source spec.
        """
        self._layer = layer
        self._source = source
        self._grid = mosaic.master_grid(layer)
        self._specs = mosaic.strip_specs(self._grid, source.export_max_h, source.export_max_w)
        self._client = ArcGisLatestClient(source.service_url)

    def reachable(self) -> bool:
        """Whether the service answers its metadata endpoint."""
        return self._client.reachable()

    def list_frames(self) -> list[int]:
        """The instant(s) the service's current product is valid for."""
        source = self._source
        try:
            return self._client.list_times(source.catalog, source.where, source.time_field)
        except httpx.HTTPError as exc:
            raise SourceError(f'catalog query failed: {exc}') from exc

    def render(self, frame_ms: int) -> Iterable[Tile]:
        """Export the current product's blocks, then confirm it is still ``frame_ms``."""
        source = self._source
        try:
            blocks = [
                self._client.export(source.export, spec.bbox, spec.size, source.export_params)
                for spec in self._specs
            ]
        except httpx.HTTPError as exc:
            raise SourceError(f'export failed: {exc}') from exc
        if frame_ms not in self.list_frames():
            raise SourceError('upstream replaced the product during capture')
        master = mosaic.assemble_master(self._grid, self._specs, blocks)
        return mosaic.pyramid_tiles(master, self._grid, self._layer)

    def close(self) -> None:
        """Close the service connection pool."""
        self._client.close()


def open_driver(layer: RasterLayer) -> FrameDriver:
    """Build the driver for a layer's source spec.

    Args:
        layer: The raster layer to capture.

    Returns:
        The driver; the caller closes it.

    Raises:
        TypeError: The layer names a source kind with no driver.
    """
    source = layer.source
    if isinstance(source, ImageServerTime):
        return ImageServerTimeDriver(layer, source)
    if isinstance(source, ArcGisLatest):
        return ArcGisLatestDriver(layer, source)
    raise TypeError(f'no driver for source spec {type(source).__name__}')
