# Copyright 2026 Alexey Guseynov (kibergus). All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ==============================================================================

"""Tests for PlotCache targeted invalidation, LRU eviction, and HTTP cache headers."""

from collections.abc import Iterator
import itertools
from unittest.mock import patch

from flask import Flask
import pandas as pd
import pytest

from plot_handlers import PlotCache, _generate_plot_filename, make_plot_response


@pytest.fixture
def plot_cache() -> Iterator[PlotCache]:
    cache = PlotCache(maxsize=10)
    cache.invalidate(None)
    yield cache
    cache.invalidate(None)
    cache.close()


def test_plot_cache_targeted_invalidation(plot_cache: PlotCache) -> None:
    plot_cache.set('key1', b'data1', session_ids=['sess_A', 'sess_B'])
    plot_cache.set('key2', b'data2', session_ids=['sess_B', 'sess_C'])
    plot_cache.set('key3', b'data3', session_ids=['sess_D'])

    assert plot_cache.get('key1') == b'data1'
    assert plot_cache.get('key2') == b'data2'
    assert plot_cache.get('key3') == b'data3'

    plot_cache.invalidate([])
    assert plot_cache.get('key1') == b'data1'

    plot_cache.invalidate(['sess_A'])
    assert plot_cache.get('key1') is None
    assert plot_cache.get('key2') == b'data2'
    assert plot_cache.get('key3') == b'data3'

    plot_cache.invalidate('sess_D')
    assert plot_cache.get('key3') is None
    assert plot_cache.get('key2') == b'data2'

    plot_cache.invalidate(None)
    assert plot_cache.get('key2') is None


def test_plot_cache_prefix_suffix_invalidation(plot_cache: PlotCache) -> None:
    short_id = '11_44_bambino_r2r_bambino_practice_4'
    full_id = f'2026_10_11_Shenington_{short_id}'

    plot_cache.set('short_id_plot', b'plot_data_1', session_ids=[short_id])
    plot_cache.set('other_plot', b'plot_data_2', session_ids=['12_00_cadet_heat_1'])

    plot_cache.invalidate([full_id])
    assert plot_cache.get('short_id_plot') is None
    assert plot_cache.get('other_plot') == b'plot_data_2'

    plot_cache.set('full_id_plot', b'plot_data_3', session_ids=[full_id])
    plot_cache.invalidate([short_id])
    assert plot_cache.get('full_id_plot') is None
    assert plot_cache.get('other_plot') == b'plot_data_2'


def test_plot_cache_cross_worker_shared_db(plot_cache: PlotCache) -> None:
    worker2_cache = PlotCache(maxsize=10)
    try:
        plot_cache.set('violin_plot_bambino', b'violin_png_bytes', session_ids=['11_44_practice_4'])
        assert worker2_cache.get('violin_plot_bambino') == b'violin_png_bytes'

        worker2_cache.invalidate(['2026_10_11_Shenington_11_44_practice_4'])
        assert plot_cache.get('violin_plot_bambino') is None
        assert worker2_cache.get('violin_plot_bambino') is None
    finally:
        worker2_cache.close()


def test_plot_cache_lru_eviction() -> None:
    cache = PlotCache(maxsize=3)
    try:
        cache.invalidate(None)
        with patch('plot_handlers.time.time', side_effect=itertools.count(100.0, 1.0)):
            cache.set('item1', b'val1')
            cache.set('item2', b'val2')
            cache.set('item3', b'val3')

            # Touch item1 so item2 becomes the least recently used entry
            assert cache.get('item1') == b'val1'
            cache.set('item4', b'val4')

        assert cache.get('item1') == b'val1'
        assert cache.get('item2') is None
        assert cache.get('item3') == b'val3'
        assert cache.get('item4') == b'val4'

        zero_cache = PlotCache(maxsize=0)
        zero_cache.set('zero_key', b'val')
        assert zero_cache.get('zero_key') is None
        zero_cache.close()
    finally:
        cache.invalidate(None)
        cache.close()


def test_make_plot_response_headers_and_etag() -> None:
    test_app = Flask(__name__)
    png_bytes = b'fake_png_data_12345'

    with test_app.test_request_context('/plots/test.png'):
        resp = make_plot_response(png_bytes, filename='plot.png')
        assert resp.status_code == 200
        assert resp.headers.get('Cache-Control') == 'no-cache, must-revalidate'
        assert resp.headers.get('Content-Disposition') == 'inline; filename="plot.png"'
        etag = resp.headers.get('ETag')
        assert etag is not None and etag.startswith('"') and etag.endswith('"')

        resp_sanitized = make_plot_response(png_bytes, filename='bad"\r\nplot.png')
        assert resp_sanitized.headers.get('Content-Disposition') == 'inline; filename="badplot.png"'

    for hdr in (etag, f'W/{etag}', f'"other", {etag}', '*'):
        with test_app.test_request_context('/plots/test.png', headers={'If-None-Match': hdr}):
            resp_304 = make_plot_response(png_bytes)
            assert resp_304.status_code == 304
            assert resp_304.headers.get('Cache-Control') == 'no-cache, must-revalidate'
            assert resp_304.headers.get('ETag') == etag
            assert len(resp_304.get_data()) == 0

    assert _generate_plot_filename([pd.DataFrame()], 'fallback') == 'fallback.png'
