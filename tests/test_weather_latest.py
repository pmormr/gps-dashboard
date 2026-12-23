"""Tests for the latest-only ArcGIS source: params, catalog parse, the driver.

A MockTransport stands in for the service, so the driver's one real rule —
refuse a frame whose product was replaced mid-capture — is exercised without
the network.
"""

from __future__ import annotations

import io
import json
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from PIL import Image

from weather import drivers, source
from weather.registry import RAIN_1H, RAIN_24H, RAIN_72H, RASTER_LAYERS, SNOW, ArcGisLatest
from weather.source import SourceError

#: A small layer so a capture is one cheap block.
SMALL = replace(RAIN_24H, lon_bounds=(-106.0, -104.0), lat_bounds=(39.0, 40.5), max_zoom=6)


def _png(color: tuple[int, int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new('RGBA', (8, 8), color).save(buf, format='PNG')
    return buf.getvalue()


def _service(times: list[list[int]], *, color=(0, 60, 255, 255)) -> tuple[httpx.Client, list]:
    """A fake service whose catalog answers ``times[n]`` on its n-th query."""
    seen: list[httpx.Request] = []
    queries = iter(times)

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith('/query'):
            rows = [{'attributes': {'idp_validendtime': t}} for t in next(queries)]
            return httpx.Response(200, json={'features': rows})
        if request.url.path.endswith('/exportImage'):
            return httpx.Response(200, content=_png(color), headers={'content-type': 'image/png'})
        return httpx.Response(200, json={})

    return httpx.Client(transport=httpx.MockTransport(handle)), seen


def _driver(client: httpx.Client) -> drivers.ArcGisLatestDriver:
    assert isinstance(SMALL.source, ArcGisLatest)
    driver = drivers.ArcGisLatestDriver(SMALL, SMALL.source)
    driver._client._client = client
    return driver


def test_catalog_params_and_parse_times():
    params = source.latest_catalog_params("idp_subset='conus_QPE_24H'", 'idp_validendtime')
    assert params['where'] == "idp_subset='conus_QPE_24H'"
    assert params['outFields'] == 'idp_validendtime'
    reply = {
        'features': [
            {'attributes': {'idp_validendtime': 2000}},
            {'attributes': {'idp_validendtime': 3000}},
            {'attributes': {'idp_validendtime': 2000}},
            {'attributes': {'idp_validendtime': None}},
        ]
    }
    assert source.parse_times(reply, 'idp_validendtime') == [3000, 2000]
    with pytest.raises(SourceError, match='catalog error'):
        source.parse_times({'error': {'code': 400}}, 'idp_validendtime')


def test_export_params_carry_the_source_rules_and_no_time():
    params = source.latest_export_params((0.0, 1.0, 2.0, 3.0), (64, 32), (('layers', 'show:3'),))
    assert params['bbox'] == '0.0,1.0,2.0,3.0'
    assert params['size'] == '64,32'
    assert params['imageSR'] == '3857'
    assert params['layers'] == 'show:3'
    assert 'time' not in params


def test_driver_lists_the_current_product():
    client, _seen = _service([[5000]])
    assert _driver(client).list_frames() == [5000]


def test_driver_renders_the_current_product():
    client, seen = _service([[5000]])
    tiles = list(_driver(client).render(5000))
    assert tiles
    assert all(z in (2, 3, 4, 5, 6) for z, _x, _y, _tile in tiles)
    exports = [r for r in seen if r.url.path.endswith('/exportImage')]
    assert len(exports) == 1
    assert json.loads(exports[0].url.params['mosaicRule'])['where'] == "idp_subset='conus_QPE_24H'"
    assert json.loads(exports[0].url.params['renderingRule']) == {'rasterFunction': 'rft_24hr'}


def test_driver_refuses_a_product_replaced_during_capture():
    client, _seen = _service([[6000]])
    with pytest.raises(SourceError, match='replaced the product'):
        _driver(client).render(5000)


def test_driver_wraps_a_failed_export():
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    driver = _driver(httpx.Client(transport=httpx.MockTransport(handle)))
    with pytest.raises(SourceError, match='export failed'):
        driver.render(5000)
    with pytest.raises(SourceError, match='catalog query failed'):
        driver.list_frames()


def test_open_driver_picks_the_latest_only_driver():
    driver = drivers.open_driver(SNOW)
    try:
        assert isinstance(driver, drivers.ArcGisLatestDriver)
    finally:
        driver.close()


@pytest.mark.parametrize(('layer', 'hours'), [(RAIN_1H, 1), (RAIN_24H, 24), (RAIN_72H, 72)])
def test_rain_layers_name_their_subset_and_renderer(layer, hours):
    spec = layer.source
    assert isinstance(spec, ArcGisLatest)
    assert layer.id == f'rain_{hours}h'
    rules = dict(spec.export_params)
    assert json.loads(rules['mosaicRule'])['where'] == spec.where
    assert spec.where == f"idp_subset='conus_QPE_{hours:02d}H'"
    assert json.loads(rules['renderingRule']) == {'rasterFunction': f'rft_{hours}hr'}
    assert len(layer.legend) == 24
    assert layer.cadence == timedelta(hours=1)
    assert layer.keep_empty


def test_snow_exports_fit_the_map_server_cap():
    from weather import mosaic

    spec = SNOW.source
    assert isinstance(spec, ArcGisLatest)
    blocks = mosaic.strip_specs(mosaic.master_grid(SNOW), spec.export_max_h, spec.export_max_w)
    assert all(w <= 4096 and h <= 4096 for (w, h) in (block.size for block in blocks))
    assert len(SNOW.legend) == 11


def test_registry_order_is_the_draw_order():
    assert list(RASTER_LAYERS) == [
        'snow',
        'rain_1h',
        'rain_24h',
        'rain_72h',
        'temp',
        'temp_fcst',
        'radar',
    ]
