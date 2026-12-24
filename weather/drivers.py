"""Source drivers — one per source-spec kind, behind one protocol.

The fetcher's capture loop (prune → diff → capture → pack) is the same for
every raster layer; what differs is how a source enumerates its frames and
turns one into pyramid tiles. A driver owns exactly that, so a new upstream
kind is a source spec in ``weather/registry.py`` plus a driver here.

Every upstream failure surfaces as :class:`~weather.source.SourceError`, so the
capture loop has one thing to catch.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime
from typing import Protocol

import httpx
from PIL import Image

from weather import grib, mosaic, valuetiles
from weather.archive import duration_ms
from weather.registry import (
    ArcGisLatest,
    GribIndexed,
    GribIssuance,
    ImageServerTime,
    RasterLayer,
)
from weather.source import (
    REPO_USER_AGENT,
    ArcGisLatestClient,
    ImageServerClient,
    NotPublished,
    SourceError,
)

#: One pyramid tile: ``(z, x, y, image)``.
Tile = tuple[int, int, int, Image.Image]


class FrameDriver(Protocol):
    """What the capture loop needs from a source.

    Attributes:
        lists_offline: Whether :meth:`list_frames` works without a request —
            the source's frames are enumerable and stay available, so the
            loop can find (and refill) holes before it touches the network.
    """

    lists_offline: bool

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

    lists_offline = False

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

    lists_offline = False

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


#: How a GRIB field's native value becomes a layer scale's unit.
CONVERSIONS: dict[str, Callable[[float], float]] = {
    'kelvin_to_fahrenheit': lambda kelvin: (kelvin - 273.15) * 9 / 5 + 32,
}

_HOUR_MS = 3_600_000

#: Sent on every request to a GRIB host (an injected client carries none).
_GRIB_HEADERS = {'User-Agent': REPO_USER_AGENT}


def _now_ms() -> int:
    """Current time in epoch-ms."""
    return int(datetime.now(UTC).timestamp() * 1000)


class GribIndexedDriver:
    """Driver for :class:`~weather.registry.GribIndexed` (RTMA temperature).

    Frames are the whole UTC hours inside the layer's retention, up to the
    newest one old enough to be published — listed with no request. A frame
    is one ranged read of the cycle's file (found through its ``.idx``),
    decoded straight to the layer scale's palette indices and warped into a
    value-index pyramid (``weather/grib.py``, ``weather/valuetiles.py``).
    """

    lists_offline = True

    def __init__(
        self,
        layer: RasterLayer,
        source: GribIndexed,
        *,
        clock: Callable[[], int] = _now_ms,
        client: httpx.Client | None = None,
    ) -> None:
        """Bind the driver to a layer.

        Args:
            layer: The layer being captured (its ``scale`` is required).
            source: The layer's source spec.
            clock: Current time in epoch-ms (tests inject a fixed one).
            client: An httpx client to use (tests inject a MockTransport).

        Raises:
            ValueError: The layer has no value scale.
        """
        if layer.scale is None:
            raise ValueError(f'layer {layer.id} needs a value scale')
        scale, convert = layer.scale, CONVERSIONS[source.convert]
        self._layer = layer
        self._source = source
        self._clock = clock
        self._to_index = lambda native: valuetiles.index_of(scale, convert(native))
        self._client = client or httpx.Client(timeout=120.0)

    def _url(self, frame_ms: int) -> str:
        """The URL of the cycle file for a frame hour."""
        cycle = datetime.fromtimestamp(frame_ms / 1000, tz=UTC)
        return f'{self._source.bucket_url.rstrip("/")}/{cycle.strftime(self._source.path)}'

    def reachable(self, timeout: float = 8.0) -> bool:
        """Whether the archive answers (a one-key listing of the bucket)."""
        try:
            resp = self._client.get(
                self._source.bucket_url,
                params={'list-type': '2', 'max-keys': '1'},
                headers=_GRIB_HEADERS,
                timeout=timeout,
            )
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    def list_frames(self) -> list[int]:
        """Every hour from the newest publishable one back through retention."""
        now = self._clock()
        newest = (now - duration_ms(self._layer.publish_lag)) // _HOUR_MS * _HOUR_MS
        oldest = now - duration_ms(self._layer.retention)
        return list(range(newest, oldest - 1, -_HOUR_MS))

    def render(self, frame_ms: int) -> Iterable[Tile]:
        """Read the frame hour's field by byte range and build its pyramid.

        Raises:
            NotPublished: The cycle's file is not in the archive yet.
            SourceError: The fetch or the decode failed.
        """
        url = self._url(frame_ms)
        try:
            index = self._client.get(f'{url}.idx', headers=_GRIB_HEADERS)
            if index.status_code == 404:
                raise NotPublished('cycle not published')
            index.raise_for_status()
            span = grib.parse_index(index.text).get(self._source.message)
            if span is None:
                raise SourceError(f'no {self._source.message!r} message in the cycle index')
            first, last = span
            span_header = {'Range': f'bytes={first}-{"" if last is None else last}'}
            message = self._client.get(url, headers=_GRIB_HEADERS | span_header)
            message.raise_for_status()
        except httpx.HTTPError as exc:
            raise SourceError(f'fetch failed: {exc}') from exc
        try:
            field = grib.decode_indexed(message.content, self._to_index)
        except grib.GribError as exc:
            raise SourceError(f'decode failed: {exc}') from exc
        if round(field.valid_time.timestamp() * 1000) != frame_ms:
            raise SourceError(f'cycle is valid {field.valid_time:%Y-%m-%d %H:%MZ}, not the frame')
        return valuetiles.pyramid_tiles(field, self._layer)

    def close(self) -> None:
        """Close the archive connection pool."""
        self._client.close()


class IssuanceSource:
    """Reader for :class:`~weather.registry.GribIssuance` (forecast temperature).

    Not a :class:`FrameDriver`: an issuance is fetched whole and yields every
    frame at once, so the capture loop is ``tools.fetch_weather.fetch_issuance``.
    The issuance's files are read one after another, so only one is held in
    memory at a time.
    """

    def __init__(
        self, layer: RasterLayer, source: GribIssuance, *, client: httpx.Client | None = None
    ) -> None:
        """Bind the reader to a layer.

        Args:
            layer: The layer being captured (its ``scale`` is required).
            source: The layer's source spec.
            client: An httpx client to use (tests inject a MockTransport).

        Raises:
            ValueError: The layer has no value scale.
        """
        if layer.scale is None:
            raise ValueError(f'layer {layer.id} needs a value scale')
        scale, convert = layer.scale, CONVERSIONS[source.convert]
        self._source = source
        self._to_index = lambda native: valuetiles.index_of(scale, convert(native))
        self._client = client or httpx.Client(timeout=300.0, follow_redirects=True)

    def last_modified(self, timeout: float = 15.0) -> str:
        """The current issuance's identity: every file's ``Last-Modified``.

        One ``HEAD`` per file — no download. The stamps are joined in file
        order, so a change to any file changes the answer.

        Raises:
            SourceError: The server did not answer (off-grid) or sent no date.
        """
        stamps: list[str] = []
        for url in self._source.urls:
            try:
                resp = self._client.head(url, headers=_GRIB_HEADERS, timeout=timeout)
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                raise SourceError(f'issuance check failed: {exc}') from exc
            stamp = resp.headers.get('last-modified')
            if not stamp:
                raise SourceError('issuance has no Last-Modified')
            stamps.append(str(stamp))
        return ' | '.join(stamps)

    def fields(self) -> Iterator[grib.IndexedField]:
        """Download the issuance's files in turn and decode their messages.

        Yields:
            Each field, file by file, in file order (ascending valid time
            within a file).

        Raises:
            SourceError: A download failed or a message could not be decoded.
        """
        for url in self._source.urls:
            try:
                resp = self._client.get(url, headers=_GRIB_HEADERS)
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                raise SourceError(f'issuance download failed: {exc}') from exc
            try:
                for message in grib.iter_messages(resp.content):
                    yield grib.decode_indexed(message, self._to_index)
            except grib.GribError as exc:
                raise SourceError(f'decode failed: {exc}') from exc

    def close(self) -> None:
        """Close the connection pool."""
        self._client.close()


def open_issuance(layer: RasterLayer) -> IssuanceSource:
    """Build the issuance reader for a layer on a :class:`GribIssuance` source.

    Raises:
        TypeError: The layer is on another source kind.
    """
    if not isinstance(layer.source, GribIssuance):
        raise TypeError(f'layer {layer.id} is not an issuance layer')
    return IssuanceSource(layer, layer.source)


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
    if isinstance(source, GribIndexed):
        return GribIndexedDriver(layer, source)
    raise TypeError(f'no driver for source spec {type(source).__name__}')
