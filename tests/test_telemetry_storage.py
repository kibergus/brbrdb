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

"""Comprehensive tests for .brtc columnar storage, multi-block wire format, multi-stream upload, and compaction."""

from __future__ import annotations

import io
import json
import math
from pathlib import Path
import struct
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

import brotli  # type: ignore[import-untyped]
import numpy as np
import pandas as pd
import pytest

import _telemetry_native
import app as flask_app
from mcp_server import image_tools, server as mcp_server
from race_tools import assetto_corsa, rfactor, track_data as rt_track_data
import telemetry_brtc
import telemetry_calculators
import telemetry_store
from utils import compact_sessions, compaction_daemon, recompute_channels


def _load_npz_from_receipt(client: Any, receipt: dict[str, Any]) -> Any:
    assert 'data' not in receipt
    assert receipt.get('schema') == 'brbr.telemetry_npz.v1'
    parsed = urlsplit(str(receipt['npz_url']))
    target = f'{parsed.path}?{parsed.query}' if parsed.query else parsed.path
    resp = client.get(target, environ_base={'REMOTE_ADDR': '192.168.1.100'})
    assert resp.status_code == 200
    assert resp.headers.get('Content-Type') == 'application/x-npz'
    return np.load(io.BytesIO(resp.data), allow_pickle=False)


def _pack_brt1_stream(
    metadata: dict[str, Any],
    channels: list[dict[str, Any]],
    rows: list[list[float]],
    include_eos: bool = True,
) -> bytes:
    """Build a valid raw BRT1 binary stream from metadata, channel specs, and sample rows."""
    out = bytearray()
    out.extend(telemetry_store.pack_brt1_chunk(0x01, b'BRT1'))
    meta_bytes = json.dumps({'metadata': metadata, 'channels': channels}).encode('utf-8')
    out.extend(telemetry_store.pack_brt1_chunk(0x02, meta_bytes))

    m = len(channels)
    scales = [float(c['scale']) for c in channels]
    current: list[float] | None = None

    for row in rows:
        need_baseline = current is None
        deltas = [0] * m
        if not need_baseline and current is not None:
            for j in range(m):
                v = row[j]
                if math.isnan(v):
                    deltas[j] = -32768
                elif math.isnan(current[j]):
                    need_baseline = True
                    break
                else:
                    q = int(round((v - current[j]) / scales[j]))
                    if q < -32767 or q > 32767:
                        need_baseline = True
                        break
                    deltas[j] = q

        if need_baseline:
            out.extend(telemetry_store.pack_brt1_chunk(0x03, struct.pack(f'<{m}d', *row)))
            current = list(row)
        else:
            assert current is not None
            out.extend(telemetry_store.pack_brt1_chunk(0x04, struct.pack(f'<{m}h', *deltas)))
            for j in range(m):
                if deltas[j] == -32768:
                    current[j] = math.nan
                else:
                    current[j] += deltas[j] * scales[j]

    if include_eos:
        out.extend(telemetry_store.pack_brt1_chunk(0xFF, b''))
    return bytes(out)


def _count_raw_blocks(brotli_payload: bytes) -> list[tuple[float, float, int]]:
    """Return [(offset, scale, count), ...] across all 20-byte block headers in a Brotli channel payload."""
    raw = brotli.decompress(brotli_payload)
    blocks: list[tuple[float, float, int]] = []
    pos = 0
    while pos + 20 <= len(raw):
        offset_val, scale_val, count = struct.unpack('<ddI', raw[pos:pos + 20])
        blocks.append((offset_val, scale_val, count))
        pos += 20 + count * 2
    assert pos == len(raw)
    return blocks


def test_multiblock_encoding_pit_jumps_and_arbitrary_header_scales() -> None:
    """Verify multi-block splits on large jumps and strict adherence to header scale (never assuming 0.0001)."""
    # 1. Pit-lane pause in Time with preferred_scale=0.0001 (max single step ~3.2767s -> 180s jump forces new block)
    t_stint1 = np.linspace(36000.0, 36005.0, 51, dtype=np.float64)
    t_stint2 = np.linspace(36185.0, 36190.0, 51, dtype=np.float64)
    time_arr = np.concatenate([t_stint1, [np.nan, np.nan], t_stint2])

    encoded = _telemetry_native.encode_channel_blocks(time_arr, 0.0001)
    blocks = _count_raw_blocks(encoded)
    assert len(blocks) >= 2
    assert blocks[0][1] == pytest.approx(0.0001)

    decoded = _telemetry_native.decode_channel_blocks(encoded)
    assert len(decoded) == len(time_arr)
    assert np.isnan(decoded[51]) and np.isnan(decoded[52])
    finite_mask = np.isfinite(time_arr)
    assert np.max(np.abs(decoded[finite_mask] - time_arr[finite_mask])) < 1e-4

    # 2. Manually construct a two-block payload with completely distinct custom scales (0.25 and 0.007)
    # to guarantee decode_channel_blocks reads scale strictly from each 20-byte block header.
    b1_hdr = struct.pack('<ddI', 100.0, 0.25, 3)
    b1_del = struct.pack('<3h', 0, 4, -2)  # -> [100.0, 101.0, 100.5]
    b2_hdr = struct.pack('<ddI', -50.0, 0.007, 3)
    b2_del = struct.pack('<3h', 0, 100, -32768)  # -> [-50.0, -49.3, NaN]
    custom_compressed = brotli.compress(b1_hdr + b1_del + b2_hdr + b2_del, quality=4)

    dec_custom = _telemetry_native.decode_channel_blocks(custom_compressed)
    assert len(dec_custom) == 6
    assert np.allclose(dec_custom[:5], [100.0, 101.0, 100.5, -50.0, -49.3], atol=1e-9)
    assert np.isnan(dec_custom[5])


def test_brtc_container_zero_copy_and_post_processing(tmp_path: Path) -> None:
    """Verify .brtc atomic creation, zero-copy slice serving, Speed * 3.6, and KartSim smoothing."""
    brtc_file = str(tmp_path / 'sample.primary.brtc')
    cols = {
        'Time': np.array([1000.0, 1000.1, 1000.2, 1000.3, 1000.4], dtype=np.float64),
        'Speed': np.array([10.0, 15.0, 20.0, 25.0, 30.0], dtype=np.float64),
        'GForceLat': np.array([1.0, 2.0, 3.0, 4.0, 5.0], dtype=np.float64),
        'Throttle': np.array([20.0, 40.0, 60.0, 80.0, 100.0], dtype=np.float64),
    }
    manifest = telemetry_brtc.write_brtc(
        brtc_file,
        columns=cols,
        metadata={'driver_name': 'Alice', 'league': 'kartsim'},
        preferred_scales={'Time': 0.0001},
    )
    assert manifest['row_count'] == 5

    # 1. Zero-copy pass-through: served bytes for Throttle must equal exact raw file slice bytes
    th_meta = manifest['columns']['Throttle']
    with open(brtc_file, 'rb') as f:
        f.seek(int(th_meta['offset']))
        disk_slice = f.read(int(th_meta['length']))

    served_throttle = telemetry_brtc.serve_brtc_column(
        brtc_file, 'Throttle', is_speed=False, should_smooth=False
    )
    assert served_throttle == disk_slice

    # 2. Speed post-processing (* 3.6 m/s -> km/h)
    served_speed = telemetry_brtc.serve_brtc_column(
        brtc_file, 'Speed', is_speed=True, should_smooth=False
    )
    assert served_speed is not None
    dec_speed = _telemetry_native.decode_channel_blocks(served_speed)
    assert np.allclose(dec_speed, cols['Speed'] * 3.6, atol=1e-3)

    # 3. KartSim 5-sample smoothing on GForceLat ([1,2,3,4,5] -> [2.0, 2.5, 3.0, 3.5, 4.0])
    served_glat = telemetry_brtc.serve_brtc_column(
        brtc_file, 'GForceLat', is_speed=False, should_smooth=True
    )
    assert served_glat is not None
    dec_glat = _telemetry_native.decode_channel_blocks(served_glat)
    assert np.allclose(dec_glat, [2.0, 2.5, 3.0, 3.5, 4.0], atol=1e-3)


def test_stream_upload_reconnects_aux_streams_ephemeral_serving_and_compaction(tmp_path: Path) -> None:
    """End-to-end test: aux-before-primary, primary reconnect overlap pruning, live serving, and 10m compaction."""
    client = flask_app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {'drivers': ['Driver A'], 'leagues': ['*']},
            'see_telemetry': True,
        }
    }
    base_meta = {
        'Track name': 'Rowrah',
        'Date': '2026-05-10',
        'Time': '14:30:00',
        'Driver name': 'Driver A',
        'League': 'kartsim',
        'Class': 'cadet',
        'Session': 'Practice',
        'Session ID': '14_30_practice',
    }

    # 1. Reject invalid stream names ("primary" explicitly forbidden; primary must be "" or omitted)
    bad_meta = dict(base_meta, stream='primary')
    bad_bytes = _pack_brt1_stream(
        bad_meta,
        [{'name': 'Time', 'scale': 0.001}, {'name': 'Speed', 'scale': 0.01}],
        [[0.0, 10.0]],
    )
    with patch('auth.load_keys', return_value=mock_keys), patch('upload_handlers.DATA_DIR', str(tmp_path)):
        resp_bad = client.post(
            '/api/upload/stream', data=bad_bytes, headers={'X-API-Key': 'test_key'}
        )
        assert resp_bad.status_code == 400

    # 2. Upload auxiliary EEG stream BEFORE primary stream starts (with a 15s disconnect gap between 1.0s and 16.0s)
    eeg_meta = dict(base_meta, stream='eeg_muse')
    eeg_channels = [{'name': 'Time', 'scale': 0.001}, {'name': 'AlphaPower', 'scale': 0.01}]
    eeg_rows = [
        [0.0, 10.0],
        [0.5, 20.0],
        [1.0, 30.0],
        # 15.0s gap (> 10x median dt disconnect threshold -> midpoint samples must become NaN!)
        [16.0, 70.0],
        [17.0, 80.0],
    ]
    eeg_bytes = _pack_brt1_stream(eeg_meta, eeg_channels, eeg_rows)

    # 3. Upload Primary Segment 1 ("stream" omitted for backward compatibility)
    prim_channels = [
        {'name': 'Time', 'scale': 0.001},
        {'name': 'Latitude', 'scale': 1e-7},
        {'name': 'Longitude', 'scale': 1e-7},
        {'name': 'Speed', 'scale': 0.01},
        {'name': 'Lap', 'scale': 1.0},
        {'name': 'Lap Distance', 'scale': 0.01},
    ]
    prim_rows_1 = [
        [0.0, 54.55100, -3.44200, 10.0, 1.0, 0.0],
        [0.5, 54.55105, -3.44205, 12.0, 1.0, 10.0],
        [1.0, 54.55110, -3.44210, 99.0, 1.0, 20.0],  # Will be overwritten by reconnect segment 2!
    ]
    # Primary Segment 2 reconnects at t=0.75s with explicit stream=""
    prim_meta_2 = dict(base_meta, stream='')
    prim_rows_2 = [
        [0.75, 54.55108, -3.44208, 14.0, 1.0, 15.0],
        [8.0, 54.55120, -3.44220, 16.0, 1.0, 50.0],  # Inside EEG 15s disconnect gap!
        [16.5, 54.55130, -3.44230, 18.0, 1.0, 90.0],  # Halfway between EEG 16.0 (70) and 17.0 (80) -> 75.0!
    ]

    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('upload_handlers.DATA_DIR', str(tmp_path)),
        patch('upload_handlers.db.get_track', return_value={}),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
        patch('upload_handlers.populate_db.populate_single_session', return_value='sess_1430'),
    ):
        r_eeg = client.post(
            '/api/upload/stream',
            data=eeg_bytes,
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        )
        assert r_eeg.status_code == 200

        r_p1 = client.post(
            '/api/upload/stream',
            data=_pack_brt1_stream(base_meta, prim_channels, prim_rows_1, include_eos=False),
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        )
        assert r_p1.status_code == 200

        r_p2 = client.post(
            '/api/upload/stream',
            data=_pack_brt1_stream(prim_meta_2, prim_channels, prim_rows_2, include_eos=True),
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        )
        assert r_p2.status_code == 200

    meeting_dir = tmp_path / 'kartsim' / 'cadet' / '2026_05_10_rowrah'
    tel_dir = meeting_dir / 'telemetry'
    stem = '14_30_practice_driver_a'

    # Zero intermediate CSV files written to disk!
    assert list(tel_dir.glob('*.csv')) == []
    assert (tel_dir / f'{stem}.active' / '_primary').is_dir()
    assert (tel_dir / f'{stem}.active' / 'aux_eeg_muse').is_dir()

    # 4. Serve LIVE uncompacted session via /api/telemetry, /api/telemetry/channel, and /api/telemetry/export_csv
    mock_session = MagicMock()
    mock_session.session_id = '14_30_practice'
    mock_session.session_name = '14:30 Practice'
    mock_session.meeting_dir = str(meeting_dir)

    with (
        patch('location_handlers.auth.get_current_acl', return_value={'see_telemetry': True}),
        patch('location_handlers.auth.can_see_telemetry', return_value=True),
        patch('location_handlers.db.find_sessions', return_value=[mock_session]),
        patch('location_handlers.db.load', return_value=pd.DataFrame()),
        patch('location_handlers.db.get_track', return_value={'sector_end': [], 'turns': []}),
        patch('location_handlers.plot_handlers.get_hero_names', return_value=[]),
    ):
        resp_meta = client.get('/api/telemetry?league=kartsim&class_name=cadet&date=2026-05-10&track=Rowrah')
        assert resp_meta.status_code == 200
        meta_list = resp_meta.get_json()
        assert len(meta_list) == 1
        assert 'AlphaPower' in meta_list[0]['columns']

        # Fetch pruned/merged Speed (* 3.6 -> [36.0, 43.2, 50.4, 57.6, 64.8]; stale 99.0 at t=1.0s pruned!)
        resp_sp = client.get(
            '/api/telemetry/channel?league=kartsim&class_name=cadet'
            '&date=2026-05-10&track=Rowrah&session_id=14_30_practice&channel=Speed'
        )
        assert resp_sp.status_code == 200
        dec_sp = _telemetry_native.decode_channel_blocks(resp_sp.data)
        assert np.allclose(dec_sp, [36.0, 43.2, 50.4, 57.6, 64.8], atol=0.1)

        # Fetch aligned AlphaPower on primary Time [0.0, 0.5, 0.75, 4.0 (gap->NaN), 7.5] -> [10, 20, 25, NaN, 75]
        resp_eeg = client.get(
            '/api/telemetry/channel?league=kartsim&class_name=cadet'
            '&date=2026-05-10&track=Rowrah&session_id=14_30_practice&channel=AlphaPower'
        )
        assert resp_eeg.status_code == 200
        dec_eeg = _telemetry_native.decode_channel_blocks(resp_eeg.data)
        assert len(dec_eeg) == 5
        assert np.allclose(dec_eeg[:3], [10.0, 20.0, 25.0], atol=0.1)
        assert np.isnan(dec_eeg[3])
        assert dec_eeg[4] == pytest.approx(75.0, abs=0.1)

        # On-demand CSV export works without writing any CSV file to disk
        resp_exp = client.get(
            '/api/telemetry/export_csv?league=kartsim&class_name=cadet'
            '&date=2026-05-10&track=Rowrah&session_id=14_30_practice'
        )
        assert resp_exp.status_code == 200
        assert 'AlphaPower' in resp_exp.get_data(as_text=True)
        assert list(tel_dir.glob('*.csv')) == []

    # 5. Compaction daemon respects 10-minute (600s) inactivity window
    now_ts = compaction_daemon.newest_mtime_in_active_dir(str(tel_dir / f'{stem}.active'))
    assert now_ts is not None

    # At +300s (5 minutes idle): must NOT compact
    assert compaction_daemon.scan_and_compact_idle_sessions(
        str(tmp_path), idle_seconds=600.0, now=now_ts + 300.0
    ) == 0
    assert (tel_dir / f'{stem}.active').is_dir()
    assert not (tel_dir / f'{stem}.primary.brtc').exists()

    # At +601s (>10 minutes idle): compacts into .primary.brtc + .aux.eeg_muse.brtc + .derived.brtc
    assert compaction_daemon.scan_and_compact_idle_sessions(
        str(tmp_path), idle_seconds=600.0, now=now_ts + 601.0
    ) == 1
    assert not (tel_dir / f'{stem}.active').exists()
    assert (tel_dir / f'{stem}.primary.brtc').exists()
    assert (tel_dir / f'{stem}.aux.eeg_muse.brtc').exists()
    assert (tel_dir / f'{stem}.derived.brtc').exists()

    # Native cadence preserved in .aux.eeg_muse.brtc (5 native EEG samples, while primary has 5 samples at diff times)
    aux_man = telemetry_brtc.read_brtc_manifest(str(tel_dir / f'{stem}.aux.eeg_muse.brtc'))
    assert aux_man['row_count'] == 5

    # MCP extract_raw_lap_data works seamlessly against compacted .brtc files with zero .csv on disk
    mcp_laps = image_tools.extract_raw_lap_data(
        str(tel_dir / f'{stem}.csv'), [1], ['Speed', 'AlphaPower']
    )
    assert len(mcp_laps[1]['Speed']) == 5
    assert mcp_laps[1]['Speed'][0] == pytest.approx(10.0, abs=0.05)


def test_archive_csv_compaction_deletes_csv_and_recomputes_stale_derived(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify compact_sessions migrates + deletes legacy .csv and recompute_channels refreshes stale .derived.brtc."""
    tel_dir = tmp_path / 'club100' / 'cadet' / '2026_08_29_lydd' / 'telemetry'
    tel_dir.mkdir(parents=True)
    stem = '14_59_practice_driver_a'
    csv_file = tel_dir / f'{stem}.csv'
    csv_file.write_text(
        'Format,RaceTools CSV\n'
        'Track name,Lydd\n'
        'Date,2026-08-29\n'
        'Time,14:59:00\n'
        'Driver name,Driver A\n'
        'League,club100\n'
        'Class,cadet\n'
        'Session,Practice\n'
        'Distance to rear axle,0.45\n\n'
        'Record,Time,Latitude,Longitude,Speed,Lap,Lap Distance,Yaw Rate,GForceLat\n'
        '1,2026-08-29T14:59:00.000Z,50.95000,0.90000,18.0,1,0.0,10.0,0.5\n'
        '2,2026-08-29T14:59:00.100Z,50.95010,0.90010,18.5,1,1.8,12.0,0.6\n'
        '3,2026-08-29T14:59:00.200Z,50.95020,0.90020,19.0,1,3.7,14.0,0.7\n',
        encoding='utf-8',
    )

    with patch('telemetry_store.db.get_track', return_value={}):
        matched, compacted = compact_sessions.compact_archive(str(tmp_path), dry_run=False, keep_csv=False)
        assert matched == 1
        assert compacted == 1

        # Legacy .csv is deleted and replaced by .primary.brtc + .derived.brtc
        assert not csv_file.exists()
        prim_p = tel_dir / f'{stem}.primary.brtc'
        deriv_p = tel_dir / f'{stem}.derived.brtc'
        assert prim_p.exists()
        assert deriv_p.exists()

        # Derived channels (Slip Angle Rear, Lat Force Front/Rear) computed cleanly
        d_man_1 = telemetry_brtc.read_brtc_manifest(str(deriv_p))
        assert 'Slip Angle Rear' in d_man_1['columns']
        assert d_man_1['calculators']['gyro_rear_slip']['version'] == 1

        # When fresh, recompute_archive_derived skips recomputation
        inspected, recomputed = recompute_channels.recompute_archive_derived(str(tmp_path), force=False)
        assert inspected == 1
        assert recomputed == 0

        # Bump calculator version -> recompute_archive_derived detects staleness and regenerates .derived.brtc!
        orig_calc = next(c for c in telemetry_calculators.CALCULATOR_REGISTRY if c.name == 'gyro_rear_slip')
        bumped_calc = telemetry_calculators.RegisteredCalculator(
            name=orig_calc.name,
            version=orig_calc.version + 1,
            deps_fn=orig_calc.deps_fn,
            compute_fn=orig_calc.compute_fn,
        )
        patched_registry = [
            bumped_calc if c.name == 'gyro_rear_slip' else c
            for c in telemetry_calculators.CALCULATOR_REGISTRY
        ]
        monkeypatch.setattr(telemetry_calculators, 'CALCULATOR_REGISTRY', patched_registry)

        prim_mtime_before = prim_p.stat().st_mtime_ns
        inspected2, recomputed2 = recompute_channels.recompute_archive_derived(str(tmp_path), force=False)
        assert inspected2 == 1
        assert recomputed2 == 1
        # Immutable .primary.brtc was NOT rewritten
        assert prim_p.stat().st_mtime_ns == prim_mtime_before

        d_man_2 = telemetry_brtc.read_brtc_manifest(str(deriv_p))
        assert d_man_2['calculators']['gyro_rear_slip']['version'] == orig_calc.version + 1


def test_legacy_csv_archive_edge_cases(tmp_path: Path) -> None:
    """Verify synthetic sim row dates, unresolved x/z origins keeping baked GPS, and empty CSV stubs."""
    tel_dir = tmp_path / 'acevo' / 'f1' / '2026_11_11_mod_track' / 'telemetry'
    tel_dir.mkdir(parents=True)

    # 1. Synthetic sim row date (2083-09-21 vs metadata 2026-11-11) + unknown x/z track origin
    sim_stem = '17_20_practice_driver_a'
    sim_csv = tel_dir / f'{sim_stem}.csv'
    sim_csv.write_text(
        'Format,RaceTools CSV\n'
        'Track name,Unregistered Mod Circuit\n'
        'Date,2026-11-11\n'
        'Time,17:20:00\n'
        'Driver name,Driver A\n'
        'League,acevo\n'
        'Class,f1\n'
        'Session,Practice\n\n'
        'Record,Time,x,z,Latitude,Longitude,Speed,Lap,Lap Distance\n'
        '1,2083-09-21T17:20:01.407Z,100.0,200.0,44.3439,11.7167,50.0,1,10.0\n'
        '2,2083-09-21T17:20:01.507Z,105.0,202.0,44.3440,11.7168,51.0,1,15.0\n',
        encoding='utf-8',
    )

    # 2. Header-only 9-line empty CSV stub
    empty_stem = '18_00_practice_driver_b'
    empty_csv = tel_dir / f'{empty_stem}.csv'
    empty_csv.write_text(
        'Format,RaceTools CSV\n'
        'Track name,Monza\n'
        'Date,2026-11-11\n'
        'Time,18:00:00\n'
        'Driver name,Driver B\n'
        'League,kartsim\n'
        'Class,cadet\n'
        'Session,Practice\n\n',
        encoding='utf-8',
    )

    with patch('telemetry_store.db.get_track', return_value={}):
        matched, compacted = compact_sessions.compact_archive(str(tmp_path), dry_run=False, keep_csv=False)
        assert matched == 2
        assert compacted == 2
        assert not sim_csv.exists()
        assert not empty_csv.exists()

        # Verify synthetic row date anchored to row day (17:20:01.407 = 62401.407s) & metadata date preserved
        sim_man = telemetry_brtc.read_brtc_manifest(str(tel_dir / f'{sim_stem}.primary.brtc'))
        assert sim_man['metadata']['session_start_date'] == '2026-11-11'
        assert 'Latitude' in sim_man['columns']
        assert 'Longitude' in sim_man['columns']
        t_col = telemetry_brtc.read_brtc_column(str(tel_dir / f'{sim_stem}.primary.brtc'), 'Time')
        assert t_col is not None
        assert np.allclose(t_col, [62401.407, 62401.507], atol=1e-3)

        # Verify empty stub compacted to 0-row .brtc with driver_name preserved and no pending candidates left
        assert telemetry_store.extract_driver_name(str(tel_dir), empty_stem) == 'Driver B'
        laps, cols, drv = telemetry_store.load_session_laps_and_columns(str(tel_dir), empty_stem)
        assert laps == []
        assert cols == []
        assert drv == 'Driver B'
        matched_after, _ = compact_sessions.compact_archive(str(tmp_path), dry_run=True)
        assert matched_after == 0


def _pack_batched_spikerbit_brt1(
    metadata: dict[str, Any],
    channel_name: str,
    rows: list[list[float]],
    batch_size: int = 10,
) -> bytes:
    """Pack a Spiker:bit BRT1 stream using batched 0x04 delta chunks (40B = 10x2 int16) + Brotli."""
    channels = [
        {'name': 'Time', 'scale': 0.0001},
        {'name': channel_name, 'scale': 1.0},
    ]
    scales = [0.0001, 1.0]
    raw = bytearray()
    raw.extend(telemetry_store.pack_brt1_chunk(0x01, b'BRT1'))
    meta_bytes = json.dumps({'metadata': metadata, 'channels': channels}).encode('utf-8')
    raw.extend(telemetry_store.pack_brt1_chunk(0x02, meta_bytes))

    # Initial 0x03 baseline chunk (16 bytes = 2 x float64)
    raw.extend(telemetry_store.pack_brt1_chunk(0x03, struct.pack('<2d', *rows[0])))
    current = list(rows[0])

    delta_buf = bytearray()
    in_batch = 0
    for row in rows[1:]:
        q0 = int(round((row[0] - current[0]) / scales[0]))
        q1 = int(round((row[1] - current[1]) / scales[1]))
        delta_buf.extend(struct.pack('<2h', q0, q1))
        current[0] += q0 * scales[0]
        current[1] += q1 * scales[1]
        in_batch += 1
        if in_batch == batch_size:
            raw.extend(telemetry_store.pack_brt1_chunk(0x04, bytes(delta_buf)))
            delta_buf.clear()
            in_batch = 0
    if delta_buf:
        raw.extend(telemetry_store.pack_brt1_chunk(0x04, bytes(delta_buf)))
    raw.extend(telemetry_store.pack_brt1_chunk(0xFF, b''))
    return brotli.compress(bytes(raw), quality=4, lgwin=22)


def test_spikerbit_500hz_ingest_preservation_bin_averaging_and_mcp(tmp_path: Path) -> None:
    """End-to-end verification of SPIKERBIT.md 500 Hz upload, raw preservation, 100 Hz bin averaging, and MCP."""
    client = flask_app.app.test_client()
    mock_keys = {
        'spiker_key': {
            'upload_sessions': {'leagues': ['acevo'], 'drivers': ['Max']},
            'see_leagues': ['*'],
            'see_telemetry': {'leagues': ['*'], 'drivers': ['*']},
        }
    }

    prim_meta = {
        'Track name': 'Spa-Francorchamps',
        'Date': '2026-11-11',
        'Time': '20:00:00',
        'Driver name': 'Max',
        'League': 'acevo',
        'Class': 'GT3',
        'Session': 'Practice',
        'Session ID': 'optional-session-id',
        'kart_number': '42',
    }
    spiker_meta = dict(prim_meta, stream='spikerbit')

    # Primary vehicle stream at 100 Hz (dt = 0.01s) from t = 0.00s to t = 0.39s (40 samples)
    prim_channels = [
        {'name': 'Time', 'scale': 0.0001},
        {'name': 'Latitude', 'scale': 1e-7},
        {'name': 'Longitude', 'scale': 1e-7},
        {'name': 'Speed', 'scale': 0.01},
        {'name': 'Lap', 'scale': 1.0},
        {'name': 'Lap Distance', 'scale': 0.01},
    ]
    prim_rows = [
        [round(i * 0.01, 4), 50.4372 + i * 1e-5, 5.9714 + i * 1e-5, 40.0 + i * 0.5, 1.0, float(i * 2.0)]
        for i in range(40)
    ]

    # Spiker:bit 500 Hz segments (dt = 0.002s) with mid-session mode switches:
    # - Seg 1 (0.000 .. 0.098s, 50 samples): EEG = 500 + (k // 5) * 10 + (k % 5) * 2
    #   For primary bin i=1 at t=0.01s -> Voronoi bin [0.005, 0.015) captures samples at
    #   t = [0.006, 0.008, 0.010, 0.012, 0.014] (k = 3,4,5,6,7):
    #   values = [506, 508, 510, 512, 514] -> exact mean = 510.0!
    #   Let's also include asymmetric values so point interpolation at t=0.010 would differ from bin mean:
    #   add +25 to k=7 (t=0.014s, not at t=0.010s!), shifting the 5-sample bin mean by +5.0 (515.0 vs 510.0)!
    eeg_seg1_rows: list[list[float]] = []
    for k in range(50):
        t_k = round(k * 0.002, 4)
        val_k = float(500 + (k // 5) * 10 + (k % 5) * 2 + (25 if k == 7 else 0))
        eeg_seg1_rows.append([t_k, val_k])

    # - Seg 2 (0.100 .. 0.198s, 50 samples): ECG all 0.0 (railed lead-off -> must STILL be marked active!)
    ecg_seg2_rows = [[round(0.100 + k * 0.002, 4), 0.0] for k in range(50)]

    # - Seg 3 (0.200 .. 0.298s, 50 samples): EMG = [300, 310, 320, 330, 340] repeating
    emg_seg3_rows = [[round(0.200 + k * 0.002, 4), float(300 + (k % 5) * 10)] for k in range(50)]

    # - Seg 4 (0.300 .. 0.398s, 50 samples): switch back to EEG = 600.0 (must NOT bridge EEG across 0.10..0.29s!)
    eeg_seg4_rows = [[round(0.300 + k * 0.002, 4), 600.0] for k in range(50)]

    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('upload_handlers.DATA_DIR', str(tmp_path)),
        patch('upload_handlers.db.get_track', return_value={}),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
        patch('upload_handlers.populate_db.populate_single_session', return_value='optional_session_id'),
    ):
        r_prim = client.post(
            '/api/upload/stream',
            data=brotli.compress(_pack_brt1_stream(prim_meta, prim_channels, prim_rows), quality=4),
            headers={'X-API-Key': 'spiker_key', 'Content-Encoding': 'br'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        )
        assert r_prim.status_code == 200

        for ch_name, seg_rows in [
            ('EEG', eeg_seg1_rows),
            ('ECG', ecg_seg2_rows),
            ('EMG', emg_seg3_rows),
        ]:
            r_aux = client.post(
                '/api/upload/stream',
                data=_pack_batched_spikerbit_brt1(spiker_meta, ch_name, seg_rows),
                headers={'X-API-Key': 'spiker_key', 'Content-Encoding': 'br'},
                environ_base={'REMOTE_ADDR': '192.168.1.100'},
            )
            assert r_aux.status_code == 200

    # Verify Class="GT3" normalized to "gt3" and hyphenated Session ID normalized to "optional_session_id"
    meeting_dir = tmp_path / 'acevo' / 'gt3' / '2026_11_11_spa_francorchamps'
    tel_dir = meeting_dir / 'telemetry'
    stem = 'optional_session_id_max'
    assert (tel_dir / f'{stem}.active' / 'aux_spikerbit').is_dir()

    # Verify live (uncompacted) MCP discovery & 100 Hz bin-averaged download
    mock_session = MagicMock()
    mock_session.session_id = 'optional_session_id'
    mock_session.session_name = 'Practice'
    mock_session.short_name = 'Practice'
    mock_session.date = '2026-11-11'
    mock_session.track_name = 'Spa-Francorchamps'
    mock_session.league = 'acevo'
    mock_session.class_name = ['gt3']
    mock_session.meeting_dir = str(meeting_dir)
    mock_session.meeting_folder = meeting_dir.name

    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('race_db.RaceDB.find_sessions', return_value=[mock_session]),
        patch('race_db.RaceDB.get_session_drivers', return_value=['Max']),
        patch('race_db.RaceDB.get_track', return_value={'lap_length': 7004.0, 'sector_end': [], 'turns': []}),
        patch('race_db.RaceDB.load', return_value=pd.DataFrame()),
    ):
        sessions_live = json.loads(mcp_server.list_sessions(track='Spa-Francorchamps', date='2026-11-11'))
        assert len(sessions_live) == 1
        assert {'EEG', 'ECG', 'EMG'}.issubset(set(sessions_live[0]['telemetry_channels']))

        live_dl = mcp_server.get_telemetry_data(
            session_id='optional_session_id',
            track='Spa-Francorchamps',
            date='2026-11-11',
            channels=['Speed', 'EEG', 'ECG', 'EMG'],
        )
        assert live_dl['sample_rate_hz'] == pytest.approx(100.0, abs=0.1)
        assert live_dl['row_count'] == 40
        live_npz = _load_npz_from_receipt(client, live_dl)
        # Bin i=1 (t=0.01s, bin [0.005, 0.015)) has samples [506, 508, 510, 512, 539] -> mean = 515.0 (NOT 510.0!)
        assert float(live_npz['EEG'][1]) == pytest.approx(515.0, abs=0.01)
        # During ECG mode (i=15, t=0.15s): ECG == 0.0 and EEG is NaN (not bridged)
        assert float(live_npz['ECG'][15]) == pytest.approx(0.0, abs=0.01)
        assert np.isnan(live_npz['EEG'][15])
        # During EMG mode (i=25, t=0.25s): 5 samples [300,310,320,330,340] -> mean == 320.0
        assert float(live_npz['EMG'][25]) == pytest.approx(320.0, abs=0.01)

    # First compaction (150 raw 500 Hz samples -> .aux.spikerbit.brtc)
    with patch('telemetry_store.db.get_track', return_value={}):
        assert telemetry_store.compact_driver_session(str(tel_dir), stem) is True

    aux_brtc = tel_dir / f'{stem}.aux.spikerbit.brtc'
    assert aux_brtc.exists()
    aux_man_1 = telemetry_brtc.read_brtc_manifest(str(aux_brtc))
    assert aux_man_1['row_count'] == 150
    assert aux_man_1['columns']['EEG']['preferred_scale'] == pytest.approx(1.0)
    assert aux_man_1['columns']['ECG']['has_data'] is True

    # Upload 4th segment (switching back to EEG at t=0.300..0.398s) and re-compact
    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('upload_handlers.DATA_DIR', str(tmp_path)),
        patch('upload_handlers.db.get_track', return_value={}),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
    ):
        r_seg4 = client.post(
            '/api/upload/stream',
            data=_pack_batched_spikerbit_brt1(spiker_meta, 'EEG', eeg_seg4_rows),
            headers={'X-API-Key': 'spiker_key', 'Content-Encoding': 'br'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        )
        assert r_seg4.status_code == 200

    with patch('telemetry_store.db.get_track', return_value={}):
        assert telemetry_store.compact_driver_session(str(tel_dir), stem) is True

    # Verify all 200 native 500 Hz samples preserved in .aux.spikerbit.brtc with exact scale=1.0
    aux_man_2 = telemetry_brtc.read_brtc_manifest(str(aux_brtc))
    assert aux_man_2['row_count'] == 200
    for ch in ('EEG', 'ECG', 'EMG'):
        assert aux_man_2['columns'][ch]['preferred_scale'] == pytest.approx(1.0)
    raw_aux_cols = telemetry_brtc.read_brtc_columns(str(aux_brtc), manifest=aux_man_2)
    assert np.allclose(raw_aux_cols['EEG'][:50], [r[1] for r in eeg_seg1_rows], atol=1e-6)
    assert np.all(np.isnan(raw_aux_cols['EEG'][50:150]))
    assert np.allclose(raw_aux_cols['EEG'][150:200], 600.0, atol=1e-6)

    # Verify HTTP JSON-RPC /api/mcp download after compaction
    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('race_db.RaceDB.find_sessions', return_value=[mock_session]),
        patch('race_db.RaceDB.get_session_drivers', return_value=['Max']),
        patch('race_db.RaceDB.get_track', return_value={'lap_length': 7004.0, 'sector_end': [], 'turns': []}),
        patch('race_db.RaceDB.load', return_value=pd.DataFrame()),
    ):
        mcp_resp = client.post(
            '/api/mcp',
            headers={'X-API-Key': 'spiker_key'},
            json={
                'jsonrpc': '2.0',
                'id': 99,
                'method': 'tools/call',
                'params': {
                    'name': 'get_telemetry_data',
                    'arguments': {
                        'session_id': 'optional_session_id',
                        'track': 'Spa-Francorchamps',
                        'date': '2026-11-11',
                        'channels': ['EEG', 'ECG', 'EMG'],
                        'laps': [1],
                        'start_m': 2.0,
                        'end_m': 70.0,
                    },
                },
            },
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        )
        assert mcp_resp.status_code == 200
        rpc_body = mcp_resp.get_json()
        payload = json.loads(rpc_body['result']['content'][0]['text'])
        assert payload['columns'] == ['Time', 'Lap', 'Lap Distance', 'EEG', 'ECG', 'EMG']
        mcp_npz = _load_npz_from_receipt(client, payload)
        # First sliced row is i=1 (start_m=2.0 -> t=0.01s): bin mean 515.0
        assert float(mcp_npz['EEG'][0]) == pytest.approx(515.0, abs=0.01)
        # Middle rows (0.11s..0.29s) stay NaN despite EEG resuming at 600.0 in [0.30s..0.39s]!
        idx_t015 = int(np.argmin(np.abs(mcp_npz['Time'] - 72000.15)))
        assert float(mcp_npz['Time'][idx_t015]) == pytest.approx(72000.15, abs=1e-4)
        assert np.isnan(mcp_npz['EEG'][idx_t015])
        assert float(mcp_npz['ECG'][idx_t015]) == pytest.approx(0.0, abs=0.01)
        idx_t035 = int(np.argmin(np.abs(mcp_npz['Time'] - 72000.35)))
        assert float(mcp_npz['Time'][idx_t035]) == pytest.approx(72000.35, abs=1e-4)
        assert float(mcp_npz['EEG'][idx_t035]) == pytest.approx(600.0, abs=0.01)


def test_spikerbit_mid_session_segment_without_session_id_attaches_to_primary(tmp_path: Path) -> None:
    """Verify auxiliary stream without Session ID attaches to ongoing primary session even across minute rollover."""
    client = flask_app.app.test_client()
    mock_keys = {
        'spiker_key': {
            'upload_sessions': {'leagues': ['acevo'], 'drivers': ['Max']},
            'see_leagues': ['*'],
            'see_telemetry': True,
        }
    }
    prim_meta = {
        'Track name': 'Spa-Francorchamps',
        'Date': '2026-11-11',
        'Time': '20:00:00',
        'Driver name': 'Max',
        'League': 'acevo',
        'Class': 'GT3',
        'Session': 'Practice',
    }
    prim_channels = [
        {'name': 'Time', 'scale': 0.0001},
        {'name': 'Latitude', 'scale': 1e-7},
        {'name': 'Longitude', 'scale': 1e-7},
        {'name': 'Speed', 'scale': 0.01},
        {'name': 'Lap', 'scale': 1.0},
        {'name': 'Lap Distance', 'scale': 0.01},
    ]
    # Primary samples around 20:03:15 (t = 195.00s, 195.01s relative to 20:00:00)
    prim_rows = [
        [195.00, 50.4372, 5.9714, 45.0, 1.0, 100.0],
        [195.01, 50.4373, 5.9715, 46.0, 1.0, 100.5],
        [195.02, 50.4374, 5.9716, 47.0, 1.0, 101.0],
    ]
    # Spiker:bit mode-switch segment started at 20:03:15.000 with Time relative to 20:03:15 (no Session ID!)
    aux_meta = dict(prim_meta, Time='20:03:15.000', stream='spikerbit')
    aux_rows = [[round(k * 0.002, 4), float(400 + k)] for k in range(15)]

    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('upload_handlers.DATA_DIR', str(tmp_path)),
        patch('upload_handlers.db.get_track', return_value={}),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
        patch('upload_handlers.populate_db.populate_single_session', return_value='2026_11_11_spa_20_00_practice'),
    ):
        assert client.post(
            '/api/upload/stream',
            data=_pack_brt1_stream(prim_meta, prim_channels, prim_rows),
            headers={'X-API-Key': 'spiker_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        ).status_code == 200
        assert client.post(
            '/api/upload/stream',
            data=_pack_batched_spikerbit_brt1(aux_meta, 'ECG', aux_rows),
            headers={'X-API-Key': 'spiker_key', 'Content-Encoding': 'br'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        ).status_code == 200

    tel_dir = tmp_path / 'acevo' / 'gt3' / '2026_11_11_spa_francorchamps' / 'telemetry'
    stem = '20_00_practice_max'
    assert (tel_dir / f'{stem}.active' / 'aux_spikerbit').is_dir()
    cols, _, _ = telemetry_store.read_driver_columns(str(tel_dir), stem, requested_channels=['Time', 'ECG'])
    # At t = 195.01s (bin [195.005, 195.015)), k = 3,4,5,6,7 -> [403, 404, 405, 406, 407] -> mean = 405.0!
    assert cols['ECG'][1] == pytest.approx(405.0, abs=0.01)


def test_rfactor_camera_pose_and_camera_projection_round_trip(tmp_path: Path) -> None:
    """Verify 68-channel rFactor 2 camera pose, NaN->baseline recovery, 61-ch compat, and camera_projection APIs."""
    client = flask_app.app.test_client()
    mock_keys = {
        'rf_key': {
            'upload_sessions': {'leagues': ['rfactor2'], 'drivers': ['Driver A']},
            'see_leagues': ['*'],
            'see_telemetry': True,
        }
    }
    base_meta_68 = {
        'Track name': 'Buckmore Park',
        'Date': '2026-11-15',
        'Time': '12:30:00',
        'Driver name': 'Driver A',
        'League': 'rfactor2',
        'Class': '25_ksp_senior_max',
        'Session': 'Practice',
        'kart_number': '12',
        'camera_projection': {
            'vfov_deg': 50.0,
            'resolution_px': [1920, 1080],
        },
    }
    std_channels = [
        {'name': 'Time', 'scale': 0.001},
        {'name': 'Latitude', 'scale': 1e-7},
        {'name': 'Longitude', 'scale': 1e-7},
        {'name': 'Speed', 'scale': 0.01},
        {'name': 'Lap', 'scale': 1.0},
        {'name': 'Lap Distance', 'scale': 0.01},
    ]
    cam_channels = [
        {'name': 'Local Cam Pos X', 'scale': 0.001},
        {'name': 'Local Cam Pos Y', 'scale': 0.001},
        {'name': 'Local Cam Pos Z', 'scale': 0.001},
        {'name': 'Local Cam Quat X', 'scale': 0.0001},
        {'name': 'Local Cam Quat Y', 'scale': 0.0001},
        {'name': 'Local Cam Quat Z', 'scale': 0.0001},
        {'name': 'Local Cam Quat W', 'scale': 0.0001},
    ]
    rows_68 = [
        [0.00, 51.31000, 0.50000, 30.0, 1.0, 0.0, 10.000, 1.500, -5.000, 0.0, 0.0, 0.0, 1.0],
        # mCameraType > 2 -> all 7 camera channels emit NaN (-32768 sentinel in 0x04 delta)
        [0.01, 51.31001, 0.50001, 31.0, 1.0, 2.0, math.nan, math.nan, math.nan, math.nan, math.nan, math.nan, math.nan],
        # Switch back to driving camera -> automatic 0x03 Baseline keyframe, Local Cam Quat X/Y/Z all 0.0!
        [0.02, 51.31002, 0.50002, 32.0, 1.0, 4.0, 1.234, 0.567, -8.901, 0.0, 0.0, 0.0, 1.0],
        [0.03, 51.31003, 0.50003, 33.0, 1.0, 6.0, 1.334, 0.577, -8.801, 0.0, 0.0, 0.0, 1.0],
    ]

    # Backward-compatible primary stream without camera channels or camera_projection
    base_meta_61 = {
        'Track name': 'Buckmore Park',
        'Date': '2026-11-15',
        'Time': '13:00:00',
        'Driver name': 'Driver A',
        'League': 'rfactor2',
        'Class': '25_ksp_senior_max',
        'Session': 'Qualifying',
    }
    rows_61 = [
        [0.00, 51.31000, 0.50000, 30.0, 1.0, 0.0],
        [0.01, 51.31001, 0.50001, 31.0, 1.0, 2.0],
    ]

    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('upload_handlers.DATA_DIR', str(tmp_path)),
        patch('upload_handlers.db.get_track', return_value={}),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
        patch('upload_handlers.populate_db.populate_single_session', return_value='2026_11_15_buckmore_12_30'),
    ):
        r68 = client.post(
            '/api/upload/stream',
            data=brotli.compress(_pack_brt1_stream(base_meta_68, std_channels + cam_channels, rows_68), quality=4),
            headers={'X-API-Key': 'rf_key', 'Content-Encoding': 'br'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        )
        assert r68.status_code == 200

        r61 = client.post(
            '/api/upload/stream',
            data=brotli.compress(_pack_brt1_stream(base_meta_61, std_channels, rows_61), quality=4),
            headers={'X-API-Key': 'rf_key', 'Content-Encoding': 'br'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        )
        assert r61.status_code == 200

    meeting_dir = tmp_path / 'rfactor2' / 'rotax_senior_max' / '2026_11_15_buckmore_park'
    tel_dir = meeting_dir / 'telemetry'
    stem_68 = '12_30_practice_driver_a'
    stem_61 = '13_00_qualifying_driver_a'

    meta_68_disk = json.loads((meeting_dir / '12_30_practice_metadata.json').read_text(encoding='utf-8'))
    assert meta_68_disk['camera_projection'] == {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}

    # Compact to .primary.brtc + .derived.brtc and inspect both uncompacted/compacted flows
    with patch('telemetry_store.db.get_track', return_value={}):
        assert telemetry_store.compact_driver_session(str(tel_dir), stem_68) is True
        assert telemetry_store.compact_driver_session(str(tel_dir), stem_61) is True

    prim_man = telemetry_brtc.read_brtc_manifest(str(tel_dir / f'{stem_68}.primary.brtc'))
    assert prim_man['metadata']['camera_projection'] == {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}
    for cam_col in (
        'Local Cam Pos X', 'Local Cam Pos Y', 'Local Cam Pos Z',
        'Local Cam Quat X', 'Local Cam Quat Y', 'Local Cam Quat Z', 'Local Cam Quat W',
    ):
        assert prim_man['columns'][cam_col]['has_data'] is True

    prim_cols = telemetry_brtc.read_brtc_columns(str(tel_dir / f'{stem_68}.primary.brtc'), manifest=prim_man)
    assert np.isnan(prim_cols['Local Cam Pos X'][1])
    assert np.isnan(prim_cols['Local Cam Quat W'][1])
    assert prim_cols['Local Cam Pos X'][2] == pytest.approx(1.234, abs=1e-3)
    assert prim_cols['Local Cam Quat X'][2] == pytest.approx(0.0, abs=1e-4)
    assert prim_cols['Local Cam Quat W'][2] == pytest.approx(1.0, abs=1e-4)

    deriv_cols_cam = telemetry_brtc.read_brtc_columns(str(tel_dir / f'{stem_68}.derived.brtc'))
    assert np.isnan(deriv_cols_cam['Cam Quat W'][1])
    assert deriv_cols_cam['Cam Quat W'][2] == pytest.approx(1.0, abs=1e-4)

    mock_s68 = MagicMock()
    mock_s68.session_id = '12_30_practice'
    mock_s68.session_name = '12:30 Practice'
    mock_s68.short_name = 'Practice'
    mock_s68.date = '2026-11-15'
    mock_s68.track_name = 'Buckmore Park'
    mock_s68.league = 'rfactor2'
    mock_s68.class_name = ['rotax_senior_max']
    mock_s68.meeting_dir = str(meeting_dir)
    mock_s68.meeting_folder = '2026_11_15_buckmore_park'
    mock_s68.camera_projection = {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}

    mock_s61 = MagicMock()
    mock_s61.session_id = '13_00_qualifying'
    mock_s61.session_name = '13:00 Qualifying'
    mock_s61.short_name = 'Qualifying'
    mock_s61.date = '2026-11-15'
    mock_s61.track_name = 'Buckmore Park'
    mock_s61.league = 'rfactor2'
    mock_s61.class_name = ['rotax_senior_max']
    mock_s61.meeting_dir = str(meeting_dir)
    mock_s61.meeting_folder = '2026_11_15_buckmore_park'
    mock_s61.camera_projection = None

    with (
        patch('location_handlers.auth.get_current_acl', return_value={'see_telemetry': True}),
        patch('location_handlers.auth.can_see_telemetry', return_value=True),
        patch('location_handlers.db.find_sessions', return_value=[mock_s68, mock_s61]),
        patch('location_handlers.db.load', return_value=pd.DataFrame()),
        patch('location_handlers.db.get_track', return_value={'sector_end': [], 'turns': []}),
        patch('location_handlers.plot_handlers.get_hero_names', return_value=[]),
    ):
        resp_api = client.get(
            '/api/telemetry?league=rfactor2&class_name=rotax_senior_max&date=2026-11-15&track=Buckmore+Park'
        )
        assert resp_api.status_code == 200
        api_items = resp_api.get_json()
        by_sid = {item['session_id']: item for item in api_items}
        assert by_sid['12_30_practice']['camera_projection'] == {
            'vfov_deg': 50.0,
            'resolution_px': [1920, 1080],
        }
        for c_name in (
            'Local Cam Pos X', 'Local Cam Pos Y', 'Local Cam Pos Z',
            'Local Cam Quat X', 'Local Cam Quat Y', 'Local Cam Quat Z', 'Local Cam Quat W',
            'Cam Quat X', 'Cam Quat Y', 'Cam Quat Z', 'Cam Quat W',
        ):
            assert c_name in by_sid['12_30_practice']['columns']
        assert 'camera_projection' not in by_sid['13_00_qualifying']

        resp_csv = client.get(
            '/api/telemetry/export_csv?league=rfactor2&class_name=rotax_senior_max'
            '&date=2026-11-15&track=Buckmore+Park&session_id=12_30_practice'
        )
        assert resp_csv.status_code == 200
        csv_text = resp_csv.get_data(as_text=True)
        assert 'camera_vfov_deg,50.0' in csv_text
        assert 'camera_resolution_px,1920x1080' in csv_text
        csv_lines = [line for line in csv_text.splitlines() if line.strip()]
        header_cols = csv_lines[-5].split(',')
        idx_cpx = header_cols.index('Local Cam Pos X')
        idx_cqw = header_cols.index('Local Cam Quat W')
        idx_gcqw = header_cols.index('Cam Quat W')
        row1_cells = csv_lines[-3].split(',')
        row2_cells = csv_lines[-2].split(',')
        assert row1_cells[idx_cpx] == ''
        assert row1_cells[idx_cqw] == ''
        assert row1_cells[idx_gcqw] == ''
        assert row2_cells[idx_cpx] == '1.234'
        assert row2_cells[idx_cqw] == '1.000000'
        assert row2_cells[idx_gcqw] == '1.000000'

    # Verify MCP list_sessions + get_telemetry_data expose camera_projection & NaN-preserving camera pose
    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('race_db.RaceDB.find_sessions', return_value=[mock_s68]),
        patch('race_db.RaceDB.get_session_drivers', return_value=['Driver A']),
        patch('race_db.RaceDB.get_track', return_value={'lap_length': 1200.0, 'sector_end': [], 'turns': []}),
        patch('race_db.RaceDB.load', return_value=pd.DataFrame()),
    ):
        listed = json.loads(mcp_server.list_sessions(track='Buckmore Park', date='2026-11-15'))
        assert len(listed) == 1
        assert listed[0]['camera_projection'] == {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}

        resp_mcp = client.post(
            '/api/mcp',
            headers={'X-API-Key': 'rf_key'},
            json={
                'jsonrpc': '2.0',
                'id': 101,
                'method': 'tools/call',
                'params': {
                    'name': 'get_telemetry_data',
                    'arguments': {
                        'session_id': '12_30_practice',
                        'track': 'Buckmore Park',
                        'date': '2026-11-15',
                        'channels': ['Local Cam Pos X', 'Local Cam Quat X', 'Local Cam Quat W', 'Cam Quat W'],
                    },
                },
            },
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        )
        assert resp_mcp.status_code == 200
        mcp_payload = json.loads(resp_mcp.get_json()['result']['content'][0]['text'])
        assert mcp_payload['camera_projection'] == {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}
        cam_npz = _load_npz_from_receipt(client, mcp_payload)
        assert np.isnan(cam_npz['Local Cam Pos X'][1])
        assert np.isnan(cam_npz['Cam Quat W'][1])
        assert float(cam_npz['Local Cam Pos X'][2]) == pytest.approx(1.234, abs=1e-3)
        assert float(cam_npz['Local Cam Quat W'][2]) == pytest.approx(1.0, abs=1e-4)
        assert float(cam_npz['Cam Quat W'][2]) == pytest.approx(1.0, abs=1e-4)


def test_tobii_gaze_and_face_streams_retention_rollover_and_alignment(tmp_path: Path) -> None:
    """Verify tobii_gaze (16 ch) and tobii_face (13 ch) rollover append, zero retention, scale, and NaN/gap rules."""
    client = flask_app.app.test_client()
    mock_keys = {
        'tobii_key': {
            'upload_sessions': {'leagues': ['rfactor2'], 'drivers': ['Driver A']},
            'see_leagues': ['*'],
            'see_telemetry': True,
        }
    }
    prim_meta = {
        'Track name': 'Buckmore Park',
        'Date': '2026-11-15',
        'Time': '15:00:00',
        'Driver name': 'Driver A',
        'League': 'rfactor2',
        'Class': '25_ksp_senior_max',
        'Session': 'Practice',
        'Session ID': 'tobii_sess_1',
    }
    gaze_meta = dict(prim_meta, stream='tobii_gaze')
    face_meta = dict(prim_meta, stream='tobii_face')

    prim_channels = [
        {'name': 'Time', 'scale': 0.001},
        {'name': 'Latitude', 'scale': 1e-7},
        {'name': 'Longitude', 'scale': 1e-7},
        {'name': 'Speed', 'scale': 0.01},
        {'name': 'Lap', 'scale': 1.0},
        {'name': 'Lap Distance', 'scale': 0.01},
    ]
    # 100 Hz primary from t=0.00..0.49s (50 samples)
    prim_rows = [
        [round(i * 0.01, 3), 51.3100 + i * 1e-5, 0.5000 + i * 1e-5, 30.0 + i * 0.1, 1.0, float(i * 0.5)]
        for i in range(50)
    ]

    gaze_channels = [
        {'name': 'Time', 'scale': 0.0001},
        {'name': 'Gaze X', 'scale': 0.0001},
        {'name': 'Gaze Y', 'scale': 0.0001},
        {'name': 'Gaze Unfiltered X', 'scale': 0.0001},
        {'name': 'Gaze Unfiltered Y', 'scale': 0.0001},
        {'name': 'Left Gaze X', 'scale': 0.0001},
        {'name': 'Left Gaze Y', 'scale': 0.0001},
        {'name': 'Right Gaze X', 'scale': 0.0001},
        {'name': 'Right Gaze Y', 'scale': 0.0001},
        {'name': 'Left Pupil', 'scale': 0.001},
        {'name': 'Right Pupil', 'scale': 0.001},
        {'name': 'Left Eye X', 'scale': 0.1},
        {'name': 'Left Eye Y', 'scale': 0.1},
        {'name': 'Left Eye Z', 'scale': 0.1},
        {'name': 'Right Eye X', 'scale': 0.1},
        {'name': 'Right Eye Y', 'scale': 0.1},
        {'name': 'Right Eye Z', 'scale': 0.1},
    ]

    def _gaze_row(t_s: float, gx: float, gy: float) -> list[float]:
        if math.isnan(gx):
            return [t_s] + [math.nan] * 16
        return [
            t_s, gx, gy, gx + 0.01, gy + 0.01, gx, gy, gx, gy,
            3.250, 3.300, -32.0, 10.0, 620.0, 32.0, 10.0, 620.0,
        ]

    # Seg 1: 0.00, 0.01 (0,0 top-left), 0.02 (-0.15, 1.12 unclamped!), 0.03 (NaN blink), 0.05 (0.5,0.5)
    # Gap > 0.25s from t=0.05 to t=0.35 in Seg 2!
    gaze_seg1 = [
        _gaze_row(0.000, 0.2000, 0.4000),
        _gaze_row(0.010, 0.0000, 0.0000),
        _gaze_row(0.020, -0.1500, 1.1200),
        _gaze_row(0.030, math.nan, math.nan),
        _gaze_row(0.050, 0.5000, 0.5000),
    ]
    gaze_seg2 = [
        _gaze_row(0.350, 0.7000, 0.8000),
        _gaze_row(0.370, 0.7200, 0.8200),
        _gaze_row(0.390, 0.7400, 0.8400),
    ]

    face_channels = [
        {'name': 'Time', 'scale': 0.0001},
        {'name': 'Head Pos X', 'scale': 0.01},
        {'name': 'Head Pos Y', 'scale': 0.01},
        {'name': 'Head Pos Z', 'scale': 0.01},
        {'name': 'Head Yaw', 'scale': 0.01},
        {'name': 'Head Pitch', 'scale': 0.01},
        {'name': 'Head Roll', 'scale': 0.01},
        {'name': 'Eye Blink Left', 'scale': 0.0001},
        {'name': 'Eye Blink Right', 'scale': 0.0001},
        {'name': 'Eye Squint Left', 'scale': 0.0001},
        {'name': 'Eye Squint Right', 'scale': 0.0001},
        {'name': 'Eye Wide Left', 'scale': 0.0001},
        {'name': 'Eye Wide Right', 'scale': 0.0001},
        {'name': 'Jaw Open', 'scale': 0.0001},
    ]

    def _face_row(t_s: float, yaw: float | None, blink: float = 0.0) -> list[float]:
        if yaw is None:
            return [t_s] + [math.nan] * 13
        # Keep Jaw Open strictly 0.0 across every sample to test zero-active retention!
        return [t_s, 1.0, -2.0, -60.0, yaw, 3.0, -1.5, blink, blink, 0.05, 0.05, 0.10, 0.10, 0.0]

    # Seg 1: 0.00, 0.03 (valid), 0.06 (NaN missing face), 0.09 (NaN), 0.12 (valid)
    # Gap > 0.25s from 0.12 to 0.42 in Seg 2!
    face_seg1 = [
        _face_row(0.000, 0.0, 0.05),
        _face_row(0.030, 6.0, 0.15),
        _face_row(0.060, None),
        _face_row(0.090, None),
        _face_row(0.120, 12.0, 0.25),
    ]
    face_seg2 = [
        _face_row(0.420, -5.0, 0.30),
        _face_row(0.450, -8.0, 0.40),
        _face_row(0.480, -11.0, 0.50),
    ]

    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('upload_handlers.DATA_DIR', str(tmp_path)),
        patch('upload_handlers.db.get_track', return_value={}),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
        patch('upload_handlers.populate_db.populate_single_session', return_value='tobii_sess_1'),
    ):
        assert client.post(
            '/api/upload/stream',
            data=brotli.compress(_pack_brt1_stream(prim_meta, prim_channels, prim_rows), quality=4),
            headers={'X-API-Key': 'tobii_key', 'Content-Encoding': 'br'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        ).status_code == 200

        for s_meta, s_ch, s_rows in [
            (gaze_meta, gaze_channels, gaze_seg1),
            (gaze_meta, gaze_channels, gaze_seg2),
            (face_meta, face_channels, face_seg1),
            (face_meta, face_channels, face_seg2),
        ]:
            assert client.post(
                '/api/upload/stream',
                data=brotli.compress(_pack_brt1_stream(s_meta, s_ch, s_rows), quality=4),
                headers={'X-API-Key': 'tobii_key', 'Content-Encoding': 'br'},
                environ_base={'REMOTE_ADDR': '192.168.1.100'},
            ).status_code == 200

    meeting_dir = tmp_path / 'rfactor2' / 'rotax_senior_max' / '2026_11_15_buckmore_park'
    tel_dir = meeting_dir / 'telemetry'
    stem = 'tobii_sess_1_driver_a'

    with patch('telemetry_store.db.get_track', return_value={}):
        assert telemetry_store.compact_driver_session(str(tel_dir), stem) is True

        gaze_aux = tel_dir / f'{stem}.aux.tobii_gaze.brtc'
        face_aux = tel_dir / f'{stem}.aux.tobii_face.brtc'
        deriv_p = tel_dir / f'{stem}.derived.brtc'
        assert gaze_aux.exists()
        assert face_aux.exists()

        # Verify 60s segment append, unclamped gaze retention, and all-zero Jaw Open kept active
        gaze_man = telemetry_brtc.read_brtc_manifest(str(gaze_aux))
        face_man = telemetry_brtc.read_brtc_manifest(str(face_aux))
        assert gaze_man['row_count'] == len(gaze_seg1) + len(gaze_seg2)
        assert face_man['row_count'] == len(face_seg1) + len(face_seg2)
        assert face_man['columns']['Jaw Open']['has_data'] is True

        gaze_raw = telemetry_brtc.read_brtc_columns(str(gaze_aux), manifest=gaze_man)
        assert gaze_raw['Gaze X'][1] == pytest.approx(0.0, abs=1e-4)
        assert gaze_raw['Gaze X'][2] == pytest.approx(-0.15, abs=1e-4)
        assert gaze_raw['Gaze Y'][2] == pytest.approx(1.12, abs=1e-4)
        assert np.isnan(gaze_raw['Gaze X'][3])

        # Verify derived precision preserved (0.0001 not 0.001) and NaN / >0.25s gaps never bridged
        deriv_man = telemetry_brtc.read_brtc_manifest(str(deriv_p))
        assert deriv_man['calculators']['aux_stream_align']['version'] == 3
        assert deriv_man['columns']['Gaze X']['preferred_scale'] == pytest.approx(0.0001)
        assert deriv_man['columns']['Jaw Open']['has_data'] is True

        active_cols, _ = telemetry_store.read_session_header(str(tel_dir), stem)
        for c_spec in gaze_channels[1:] + face_channels[1:]:
            assert c_spec['name'] in active_cols

        deriv_cols = telemetry_brtc.read_brtc_columns(str(deriv_p), manifest=deriv_man)
        # Gaze X: t=0.02s=-0.1500; t=0.03s=NaN blink; t=0.04s adjacent NaN->NaN
        assert deriv_cols['Gaze X'][2] == pytest.approx(-0.15, abs=1e-4)
        assert np.isnan(deriv_cols['Gaze X'][3])
        assert np.isnan(deriv_cols['Gaze X'][4])
        # Gaze X: t=0.20s inside >0.25s gap -> NaN; t=0.36s -> 0.7100
        assert np.isnan(deriv_cols['Gaze X'][20])
        assert deriv_cols['Gaze X'][36] == pytest.approx(0.71, abs=1e-3)
        # Head Yaw: t=0.01s -> 2.0; t=0.07s in NaN face window -> NaN
        assert deriv_cols['Head Yaw'][1] == pytest.approx(2.0, abs=0.05)
        assert np.isnan(deriv_cols['Head Yaw'][7])
        assert np.isnan(deriv_cols['Head Yaw'][25])  # inside >0.25s gap [0.12, 0.42]
        assert deriv_cols['Jaw Open'][1] == pytest.approx(0.0, abs=1e-4)

    # Verify MCP raw_aux_stream retrieval on both tobii_gaze and tobii_face
    mock_session = MagicMock()
    mock_session.session_id = 'tobii_sess_1'
    mock_session.session_name = 'Practice'
    mock_session.short_name = 'Practice'
    mock_session.date = '2026-11-15'
    mock_session.track_name = 'Buckmore Park'
    mock_session.league = 'rfactor2'
    mock_session.class_name = ['rotax_senior_max']
    mock_session.meeting_dir = str(meeting_dir)
    mock_session.meeting_folder = '2026_11_15_buckmore_park'
    mock_session.camera_projection = None

    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('race_db.RaceDB.find_sessions', return_value=[mock_session]),
        patch('race_db.RaceDB.get_session_drivers', return_value=['Driver A']),
        patch('race_db.RaceDB.get_track', return_value={'lap_length': 1200.0, 'sector_end': [], 'turns': []}),
        patch('race_db.RaceDB.load', return_value=pd.DataFrame()),
    ):
        for stream_name, req_cols in [
            ('tobii_gaze', ['Gaze X', 'Gaze Y', 'Left Pupil', 'Left Eye Z']),
            ('tobii_face', ['Head Yaw', 'Eye Blink Left', 'Jaw Open']),
        ]:
            resp_raw = client.post(
                '/api/mcp',
                headers={'X-API-Key': 'tobii_key'},
                json={
                    'jsonrpc': '2.0',
                    'id': 102,
                    'method': 'tools/call',
                    'params': {
                        'name': 'get_telemetry_data',
                        'arguments': {
                            'session_id': 'tobii_sess_1',
                            'track': 'Buckmore Park',
                            'date': '2026-11-15',
                            'channels': req_cols,
                            'raw_aux_stream': stream_name,
                        },
                    },
                },
                environ_base={'REMOTE_ADDR': '192.168.1.100'},
            )
            assert resp_raw.status_code == 200
            raw_payload = json.loads(resp_raw.get_json()['result']['content'][0]['text'])
            assert raw_payload['raw_aux_stream'] == stream_name
            raw_npz = _load_npz_from_receipt(client, raw_payload)
            for rc in req_cols:
                assert rc in raw_payload['columns']
                assert rc in raw_npz.files


def _ned_yaw_quat(yaw_deg: float) -> tuple[float, float, float, float]:
    """Create canonical Game/Geodetic NED + FRD quaternion for clockwise yaw_deg around +Z Down."""
    half = 0.5 * math.radians(yaw_deg)
    return (0.0, 0.0, math.sin(half), math.cos(half))


def test_gaze_kinematics_derived_channels_and_mcp_exposure(tmp_path: Path) -> None:
    """Verify NED + FRD local->geodetic quats, Kart Heading, Gaze channels, invalidation, and MCP."""
    meeting_dir = tmp_path / 'meetings' / '2026_11_15_buckmore_park'
    tel_dir = meeting_dir / 'telemetry'
    tel_dir.mkdir(parents=True)
    origin = rfactor.get_track_origin('Buckmore Park')
    proj = rfactor.RFactorCameraProjection(vfov_deg=50.0, resolution_px=(1920, 1080))

    # Clockwise right-turn sequence in Game NED + FRD (North 0 -> East 90 -> South 180 -> West 270 deg)
    # Using Buckmore Park (angle_deg=-2.0 => local_ned_yaw_offset_deg = +2.0 deg):
    # Geodetic bearings become 2.0 -> 92.0 -> 182.0 -> 272.0 deg!
    q_north = _ned_yaw_quat(0.0)
    q_east = _ned_yaw_quat(90.0)
    q_south = _ned_yaw_quat(180.0)
    q_west = _ned_yaw_quat(270.0)
    ori_quats = [q_north, q_east, q_south, q_west, q_north, q_north]
    cam_quats = ori_quats[:5] + [(math.nan, math.nan, math.nan, math.nan)]
    gaze_u_vals = [0.5, 0.85, 0.15, 0.5, math.nan, 0.5]
    gaze_v_vals = [0.5, 0.5, 0.1, 0.9, math.nan, 0.5]

    xs = [float(i) for i in range(len(ori_quats))]
    zs = [float(i) * 2.0 for i in range(len(ori_quats))]
    lats, lons = zip(*(origin.to_gps(x, z) for x, z in zip(xs, zs)))

    primary_cols = {
        'Time': np.array([i * 0.01 for i in range(len(ori_quats))], dtype=np.float64),
        'Latitude': np.array(lats, dtype=np.float64),
        'Longitude': np.array(lons, dtype=np.float64),
        'Speed': np.full(len(ori_quats), 40.0, dtype=np.float64),
        'Lap': np.ones(len(ori_quats), dtype=np.float64),
        'Lap Distance': np.array([float(i) * 2.0 for i in range(len(ori_quats))], dtype=np.float64),
        'x': np.array(xs, dtype=np.float64),
        'z': np.array(zs, dtype=np.float64),
        'Local Ori Quat X': np.array([q[0] for q in ori_quats], dtype=np.float64),
        'Local Ori Quat Y': np.array([q[1] for q in ori_quats], dtype=np.float64),
        'Local Ori Quat Z': np.array([q[2] for q in ori_quats], dtype=np.float64),
        'Local Ori Quat W': np.array([q[3] for q in ori_quats], dtype=np.float64),
        'Local Cam Pos X': np.array(xs, dtype=np.float64),
        'Local Cam Pos Y': np.full(len(ori_quats), 0.85, dtype=np.float64),
        'Local Cam Pos Z': np.array(zs, dtype=np.float64),
        'Local Cam Quat X': np.array([q[0] for q in cam_quats], dtype=np.float64),
        'Local Cam Quat Y': np.array([q[1] for q in cam_quats], dtype=np.float64),
        'Local Cam Quat Z': np.array([q[2] for q in cam_quats], dtype=np.float64),
        'Local Cam Quat W': np.array([q[3] for q in cam_quats], dtype=np.float64),
    }
    prim_scales = {
        k: telemetry_store.default_brt1_scale_for_channel(k)
        for k in primary_cols
    }
    prim_meta = {
        'track_name': 'Buckmore Park',
        'league': 'kartsim',
        'driver_name': 'Driver A',
        'session_start_date': '2026-11-15',
        'camera_projection': {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]},
    }
    stem = '15_30_practice_driver_a'
    prim_path = tel_dir / f'{stem}.primary.brtc'
    telemetry_brtc.write_brtc(
        str(prim_path),
        columns=primary_cols,
        preferred_scales=prim_scales,
        metadata=prim_meta,
        column_order=list(primary_cols.keys()),
    )

    aux_cols = {
        'Time': np.array([i * 0.01 for i in range(len(ori_quats))], dtype=np.float64),
        'Gaze X': np.array(gaze_u_vals, dtype=np.float64),
        'Gaze Y': np.array(gaze_v_vals, dtype=np.float64),
    }
    aux_path = tel_dir / f'{stem}.aux.tobii_gaze.brtc'
    telemetry_brtc.write_brtc(
        str(aux_path),
        columns=aux_cols,
        preferred_scales={'Time': 0.0001, 'Gaze X': 0.0001, 'Gaze Y': 0.0001},
        metadata={'stream': 'tobii_gaze', 'session_start_date': '2026-11-15'},
        column_order=['Time', 'Gaze X', 'Gaze Y'],
    )

    loaded_cols, _order, loaded_meta = telemetry_store.read_driver_columns(
        str(tel_dir),
        stem,
        track_data={'track_name': 'Buckmore Park', 'lap_length': 1200.0},
    )
    assert loaded_meta is not None
    expected_deriv = [
        'Ori Quat X', 'Ori Quat Y', 'Ori Quat Z', 'Ori Quat W',
        'Cam Quat X', 'Cam Quat Y', 'Cam Quat Z', 'Cam Quat W',
        'Kart Heading', 'Gaze Heading', 'Gaze Yaw Offset', 'Gaze Pitch',
    ]
    for col in expected_deriv:
        assert col in loaded_cols
    for removed_col in ('Gaze Target Lat', 'Gaze Target Lon', 'Gaze Lookahead'):
        assert removed_col not in loaded_cols

    # Verify exact agreement with race_tools NED + FRD reference math across all valid orientations
    for idx in range(4):
        exp_kart = rfactor.reconstruct_kart_heading(ori_quats[idx], origin)
        exp_gaze = rfactor.reconstruct_gaze_map_yaw(
            gaze_u_vals[idx], gaze_v_vals[idx], cam_quats[idx], proj, origin
        )
        exp_yaw_off = (exp_gaze - exp_kart + 180.0) % 360.0 - 180.0
        exp_pitch = rfactor.reconstruct_gaze_pitch_deg(
            gaze_u_vals[idx], gaze_v_vals[idx], cam_quats[idx], proj
        )
        assert loaded_cols['Kart Heading'][idx] == pytest.approx(exp_kart, abs=0.05)
        assert loaded_cols['Gaze Heading'][idx] == pytest.approx(exp_gaze, abs=0.05)
        assert loaded_cols['Gaze Yaw Offset'][idx] == pytest.approx(exp_yaw_off, abs=0.05)
        assert loaded_cols['Gaze Pitch'][idx] == pytest.approx(exp_pitch, abs=0.05)

    # Verify clockwise right-turn progression (North->East->South->West + 2 deg Buckmore offset)
    for k, exp_deg in enumerate((2.0, 92.0, 182.0, 272.0)):
        assert float(loaded_cols['Kart Heading'][k]) == pytest.approx(exp_deg, abs=0.02)

    geo_turn_quats = [
        telemetry_calculators.rt_track_data.local_ned_quat_to_geodetic_ned(q, origin)
        for q in ori_quats[:4]
    ]
    center_turn_out = telemetry_calculators.reconstruct_gaze_arrays(
        qx=np.array([q[0] for q in geo_turn_quats], dtype=np.float64),
        qy=np.array([q[1] for q in geo_turn_quats], dtype=np.float64),
        qz=np.array([q[2] for q in geo_turn_quats], dtype=np.float64),
        qw=np.array([q[3] for q in geo_turn_quats], dtype=np.float64),
        gaze_u=np.full(4, 0.5, dtype=np.float64),
        gaze_v=np.full(4, 0.5, dtype=np.float64),
        camera_projection={'vfov_deg': 50.0, 'resolution_px': [1920, 1080]},
    )
    for k, exp_deg in enumerate((2.0, 92.0, 182.0, 272.0)):
        assert float(center_turn_out['Gaze Heading'][k]) == pytest.approx(exp_deg, abs=0.01)

    # Specific physical expectations
    assert loaded_cols['Gaze Yaw Offset'][0] == pytest.approx(0.0, abs=0.05)
    assert loaded_cols['Gaze Pitch'][0] == pytest.approx(0.0, abs=0.05)
    assert loaded_cols['Gaze Yaw Offset'][1] > 15.0  # u=0.85 -> looking right
    assert loaded_cols['Gaze Pitch'][1] == pytest.approx(0.0, abs=0.05)
    assert loaded_cols['Gaze Yaw Offset'][2] < -15.0  # u=0.15 -> looking left
    assert loaded_cols['Gaze Pitch'][2] > 10.0  # v=0.1 -> looking up
    assert loaded_cols['Gaze Yaw Offset'][3] == pytest.approx(0.0, abs=0.05)
    assert loaded_cols['Gaze Pitch'][3] < -10.0  # v=0.9 -> looking down

    # Rows 4 (blink) & 5 (trackside NaN quat) must stay NaN for gaze outputs (and Cam Quat at row 5)
    for gap_idx in (4, 5):
        for col in ('Gaze Heading', 'Gaze Yaw Offset', 'Gaze Pitch'):
            assert math.isnan(float(loaded_cols[col][gap_idx]))
    assert math.isnan(float(loaded_cols['Cam Quat W'][5]))

    # Verify version provenance (sim_local_quat_to_ned=1, sim_quat_kinematics=3, gaze_kinematics=4)
    deriv_path = tel_dir / f'{stem}.derived.brtc'
    deriv_man = telemetry_brtc.read_brtc_manifest(str(deriv_path))
    assert deriv_man['calculators']['sim_local_quat_to_ned']['version'] == 1
    assert deriv_man['calculators']['sim_quat_kinematics']['version'] == 3
    assert deriv_man['calculators']['gaze_kinematics']['version'] == 4
    assert deriv_man['columns']['Gaze Heading']['preferred_scale'] == pytest.approx(0.01, abs=1e-6)
    deriv_cols = telemetry_brtc.read_brtc_columns(str(deriv_path), manifest=deriv_man)
    for removed_col in ('Gaze Target Lat', 'Gaze Target Lon', 'Gaze Lookahead'):
        assert removed_col not in deriv_cols

    # Verify stale version=3 gaze_kinematics manifest triggers regeneration to version=4
    stale_man = dict(deriv_man)
    stale_man['calculators'] = dict(deriv_man['calculators'])
    stale_man['calculators']['gaze_kinematics'] = {
        'version': 3,
        'deps_hash': deriv_man['calculators']['gaze_kinematics']['deps_hash'],
        'columns': ['Gaze Heading', 'Gaze Yaw Offset', 'Gaze Pitch'],
    }
    assert not telemetry_calculators.is_derived_manifest_fresh(
        stale_man,
        len(ori_quats),
        prim_meta,
        {'track_name': 'Buckmore Park', 'lap_length': 1200.0},
        {'tobii_gaze': str(aux_path)},
    )

    # Verify changing TrackOrigin angle_deg invalidates derived provenance automatically
    shifted_origin = rfactor.RFactorTrackOrigin(
        lat=origin.lat,
        lon=origin.lon,
        correction=telemetry_calculators.rt_track_data.Correction(
            north_m=origin.correction.north_m,
            east_m=origin.correction.east_m,
            angle_deg=origin.correction.angle_deg + 5.0,
        ),
        heading=origin.heading,
    )
    with patch('telemetry_calculators.resolve_simulator_origin', return_value=shifted_origin):
        assert not telemetry_calculators.is_derived_manifest_fresh(
            deriv_man,
            len(ori_quats),
            prim_meta,
            {'track_name': 'Buckmore Park', 'lap_length': 1200.0},
            {'tobii_gaze': str(aux_path)},
        )

    # Verify MCP get_telemetry_data exposes derived gaze channels cleanly with None for blinks
    mock_sess = MagicMock()
    mock_sess.session_id = '15_30_practice'
    mock_sess.session_name = 'Practice'
    mock_sess.short_name = 'Practice'
    mock_sess.track_name = 'Buckmore Park'
    mock_sess.date = '2026-11-15'
    mock_sess.league = 'kartsim'
    mock_sess.class_name = ['25_ksp_senior_max']
    mock_sess.meeting_dir = str(meeting_dir)
    mock_sess.meeting_folder = '2026_11_15_buckmore_park'
    mock_sess.camera_projection = {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}

    client = flask_app.app.test_client()
    mock_keys = {
        'gaze_key': {
            'see_leagues': ['*'],
            'see_telemetry': True,
        }
    }
    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('race_db.RaceDB.find_sessions', return_value=[mock_sess]),
        patch('race_db.RaceDB.get_session_drivers', return_value=['Driver A']),
        patch('race_db.RaceDB.get_track', return_value={'track_name': 'Buckmore Park', 'lap_length': 1200.0}),
        patch('race_db.RaceDB.load', return_value=pd.DataFrame()),
    ):
        resp_mcp = client.post(
            '/api/mcp',
            headers={'X-API-Key': 'gaze_key'},
            json={
                'jsonrpc': '2.0',
                'id': 103,
                'method': 'tools/call',
                'params': {
                    'name': 'get_telemetry_data',
                    'arguments': {
                        'session_id': '15_30_practice',
                        'track': 'Buckmore Park',
                        'date': '2026-11-15',
                        'channels': ['Gaze Heading', 'Gaze Yaw Offset', 'Gaze Pitch', 'Kart Heading'],
                    },
                },
            },
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        )
        assert resp_mcp.status_code == 200
        mcp_data = json.loads(resp_mcp.get_json()['result']['content'][0]['text'])
        gaze_npz = _load_npz_from_receipt(client, mcp_data)
        assert float(gaze_npz['Kart Heading'][0]) == pytest.approx(2.0, abs=0.05)
        assert float(gaze_npz['Gaze Yaw Offset'][0]) == pytest.approx(0.0, abs=0.05)
        assert float(gaze_npz['Gaze Pitch'][2]) > 10.0
        assert np.isnan(gaze_npz['Gaze Yaw Offset'][4])
        assert np.isnan(gaze_npz['Gaze Pitch'][5])


def test_gaze_kinematics_unknown_track_affine_and_pitch_symmetry() -> None:
    """Verify least-squares affine local->NED alignment on unlisted tracks and symmetric yaw/pitch."""
    n = 20
    xs = np.linspace(0.0, 60.0, n) + 5.0 * np.sin(np.linspace(0.0, 2.0 * math.pi, n))
    zs = np.linspace(0.0, 80.0, n) + 7.0 * np.cos(np.linspace(0.0, 2.0 * math.pi, n))
    origin_ref = rfactor.RFactorTrackOrigin(lat=34.87, lon=-118.26, heading=25.0)
    lats, lons = zip(*(origin_ref.to_gps(float(x), float(z)) for x, z in zip(xs, zs)))
    lat_arr = np.array(lats, dtype=np.float64)
    lon_arr = np.array(lons, dtype=np.float64)

    proj_dict = {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}
    prim_cols = {
        'Time': np.linspace(0.0, 0.2, n, dtype=np.float64),
        'Latitude': lat_arr,
        'Longitude': lon_arr,
        'x': xs,
        'z': zs,
        'Speed': np.full(n, 30.0, dtype=np.float64),
        'Local Ori Quat X': np.zeros(n, dtype=np.float64),
        'Local Ori Quat Y': np.zeros(n, dtype=np.float64),
        'Local Ori Quat Z': np.zeros(n, dtype=np.float64),
        'Local Ori Quat W': np.ones(n, dtype=np.float64),
        'Local Cam Quat X': np.zeros(n, dtype=np.float64),
        'Local Cam Quat Y': np.zeros(n, dtype=np.float64),
        'Local Cam Quat Z': np.zeros(n, dtype=np.float64),
        'Local Cam Quat W': np.ones(n, dtype=np.float64),
        'Gaze X': np.concatenate([np.array([0.5, 0.85, 0.15]), np.full(n - 3, 0.5)]),
        'Gaze Y': np.concatenate([np.array([0.5, 0.1, 0.9]), np.full(n - 3, 0.5)]),
    }
    meta_unlisted = {
        'league': 'kartsim',
        'track_name': 'Synthetic Unlisted Test Circuit',
        'camera_projection': proj_dict,
    }
    d_cols, _, _, _ = telemetry_calculators.compute_derived_columns_and_laps(
        primary_cols=prim_cols,
        metadata=meta_unlisted,
        track_info={'track_name': 'Synthetic Unlisted Test Circuit', 'lap_length': 1000.0},
    )

    # Game North (0, +1) under heading=25 deg points at compass bearing 25.0 deg!
    assert float(d_cols['Kart Heading'][0]) == pytest.approx(25.0, abs=0.02)
    assert float(d_cols['Gaze Heading'][0]) == pytest.approx(25.0, abs=0.02)
    assert float(d_cols['Gaze Yaw Offset'][0]) == pytest.approx(0.0, abs=0.01)
    assert float(d_cols['Gaze Yaw Offset'][1]) > 15.0
    assert float(d_cols['Gaze Yaw Offset'][2]) == pytest.approx(-float(d_cols['Gaze Yaw Offset'][1]), abs=0.01)
    assert float(d_cols['Gaze Pitch'][1]) > 10.0
    assert float(d_cols['Gaze Pitch'][2]) == pytest.approx(-float(d_cols['Gaze Pitch'][1]), abs=0.01)

    # Also verify hemisphere continuity when rotating across 180 deg South
    half_south = 0.5 * math.radians(179.0)
    qx_seq = np.array([0.0, 0.0], dtype=np.float64)
    qy_seq = np.array([0.0, 0.0], dtype=np.float64)
    qz_seq = np.array([math.sin(half_south), math.sin(half_south + 0.05)], dtype=np.float64)
    qw_seq = np.array([math.cos(half_south), math.cos(half_south + 0.05)], dtype=np.float64)
    rx, ry, rz, rw = telemetry_calculators.rotate_ned_quats_by_yaw_deg(
        qx_seq, qy_seq, qz_seq, qw_seq, 5.0
    )
    assert float(rx[0] * rx[1] + ry[0] * ry[1] + rz[0] * rz[1] + rw[0] * rw[1]) > 0.99


def test_sim_quat_kinematics_slip_angles_ned_frd() -> None:
    """Slip Angle Front/Rear must be centered around 0 deg (not +-180 deg) for NED+FRD quats."""
    # Sample 0->1: moving due North (course=0) with heading=0 (straight) -> rear slip=0
    # Sample 2: moving at 5 deg with heading=355 (course=5, heading=355 -> +10 deg wrap across 0/360)
    # Sample 3: moving at 355 deg with heading=5 (course=355, heading=5 -> -10 deg wrap across 0/360)
    # Sample 4: moving due East (course=90) with heading=90, toe=+10 deg (right steer) -> front slip=-10 deg
    n = 5
    lats = np.array([51.0, 51.0001, 51.0002, 51.0003, 51.0003], dtype=np.float64)
    # Construct course_deg directly via lat/lon steps:
    # 0->1: North (dlat>0, dlon=0 -> 0 deg)
    # 1->2: 5 deg clockwise from North
    # 2->3: 355 deg (-5 deg) clockwise from North
    # 3->4: East (dlat=0, dlon>0 -> 90 deg)
    cos_lat = math.cos(math.radians(51.0))
    dlat_step = 0.0001
    lats = np.array([
        51.0,
        51.0 + dlat_step,
        51.0 + dlat_step + dlat_step * math.cos(math.radians(5.0)),
        51.0 + dlat_step + dlat_step * math.cos(math.radians(5.0)) + dlat_step * math.cos(math.radians(355.0)),
        51.0 + dlat_step + dlat_step * math.cos(math.radians(5.0)) + dlat_step * math.cos(math.radians(355.0)),
    ], dtype=np.float64)
    lons = np.array([
        0.0,
        0.0,
        (dlat_step * math.sin(math.radians(5.0))) / cos_lat,
        (dlat_step * math.sin(math.radians(5.0)) + dlat_step * math.sin(math.radians(355.0))) / cos_lat,
        (dlat_step * math.sin(math.radians(5.0)) + dlat_step * math.sin(math.radians(355.0)) + dlat_step) / cos_lat,
    ], dtype=np.float64)

    headings_deg = [0.0, 0.0, 355.0, 5.0, 90.0]
    qx = np.zeros(n, dtype=np.float64)
    qy = np.zeros(n, dtype=np.float64)
    qz = np.array([math.sin(0.5 * math.radians(h)) for h in headings_deg], dtype=np.float64)
    qw = np.array([math.cos(0.5 * math.radians(h)) for h in headings_deg], dtype=np.float64)
    toe = np.array([0.0, 0.0, 0.0, 0.0, math.radians(10.0)], dtype=np.float64)

    prim_cols = {
        'Time': np.linspace(0.0, 0.4, n, dtype=np.float64),
        'Latitude': lats,
        'Longitude': lons,
        'Speed': np.full(n, 20.0, dtype=np.float64),
        'Ori Quat X': qx,
        'Ori Quat Y': qy,
        'Ori Quat Z': qz,
        'Ori Quat W': qw,
        'Toe FL': toe,
        'Toe FR': toe,
    }
    d_cols, _, _, _ = telemetry_calculators.compute_derived_columns_and_laps(
        primary_cols=prim_cols,
        metadata={'league': 'kartsim', 'track_name': 'Rowrah'},
        track_info={'track_name': 'Rowrah', 'lap_length': 1000.0},
    )

    assert float(d_cols['Slip Angle Rear'][1]) == pytest.approx(0.0, abs=0.05)
    assert float(d_cols['Slip Angle Front'][1]) == pytest.approx(0.0, abs=0.05)
    assert float(d_cols['Slip Angle Rear'][2]) == pytest.approx(10.0, abs=0.1)
    assert float(d_cols['Slip Angle Rear'][3]) == pytest.approx(-10.0, abs=0.1)
    assert float(d_cols['Slip Angle Rear'][4]) == pytest.approx(0.0, abs=0.05)
    assert float(d_cols['Slip Angle Front'][4]) == pytest.approx(-10.0, abs=0.05)


def test_compute_gps_from_local_xz_vectorized_matches_scalar() -> None:
    """Verify vectorized x/z -> GPS matches scalar TrackOrigin.to_gps across rFactor, AC, and custom origins."""
    x_arr = np.array([0.0, 125.5, -340.25, np.nan, 42.0, np.inf], dtype=np.float64)
    z_arr = np.array([0.0, -210.75, 88.125, 10.0, np.nan, 5.0], dtype=np.float64)

    origins: list[rt_track_data.TrackOrigin] = [
        rfactor.RFactorTrackOrigin(
            lat=53.0384039,
            lon=-0.6612883,
            correction=rt_track_data.Correction(north_m=-5.0, east_m=27.0, angle_deg=-0.5),
            heading=17.5,
        ),
        rfactor.RFactorTrackOrigin(lat=51.0, lon=0.0),
        assetto_corsa.AssettoCorsaTrackOrigin(
            lat=45.61389,
            lon=9.28624,
            correction=rt_track_data.Correction(north_m=819.5, east_m=-33.0, angle_deg=-0.21),
            heading=-12.25,
        ),
    ]

    class _CustomOrigin(rt_track_data.TrackOrigin):
        def to_gps(self, x: float, z: float) -> tuple[float, float]:
            return self.lat + z * 1e-5, self.lon + x * 1e-5

    origins.append(_CustomOrigin(lat=50.0, lon=-1.0))

    for origin in origins:
        lat_vec, lon_vec = telemetry_calculators.compute_gps_from_local_xz(x_arr, z_arr, origin)
        for i, (xv, zv) in enumerate(zip(x_arr, z_arr)):
            if math.isfinite(xv) and math.isfinite(zv):
                exp_lat, exp_lon = origin.to_gps(float(xv), float(zv))
                assert lat_vec[i] == pytest.approx(exp_lat, abs=1e-12)
                assert lon_vec[i] == pytest.approx(exp_lon, abs=1e-12)
            else:
                assert np.isnan(lat_vec[i])
                assert np.isnan(lon_vec[i])


def test_read_brt1_segment_header_and_selective_vectorized_decode(tmp_path: Path) -> None:
    """Verify header-only read, vectorized 0x04 delta runs, NaN stickiness, recovery, and channel subset."""
    seg_path = tmp_path / 'sample.brt1'
    meta = {
        'Track name': 'PFI',
        'Date': '2026-11-20',
        'Time': '18:30:36',
        'Driver name': 'Driver A',
        'League': 'kartsim',
        'Class': 'cadet',
        'Session': 'Practice',
    }
    channels = [
        {'name': 'Time', 'scale': 0.001},
        {'name': 'x', 'scale': 0.01},
        {'name': 'z', 'scale': 0.01},
        {'name': 'Speed', 'scale': 0.01},
        {'name': 'Avg Track Wetness', 'scale': 0.001},
        {'name': 'Lap', 'scale': 1.0},
    ]

    raw = bytearray()
    raw.extend(telemetry_store.pack_brt1_chunk(0x01, b'BRT1'))
    raw.extend(telemetry_store.pack_brt1_chunk(
        0x02, json.dumps({'metadata': meta, 'channels': channels}).encode('utf-8')
    ))
    # Row 0: baseline 0x03
    raw.extend(telemetry_store.pack_brt1_chunk(0x03, struct.pack('<6d', 0.0, 10.0, 20.0, 15.0, 0.05, 1.0)))
    # Row 1: single-sample 0x04
    raw.extend(telemetry_store.pack_brt1_chunk(0x04, struct.pack('<6h', 10, 50, -30, 25, 0, 0)))
    # Rows 2..3: batched multi-sample 0x04 where Speed & Wetness go NaN at row 2, then keep sending non-NaN deltas
    # at row 3 (NaN must stay sticky until next 0x03 keyframe!).
    row2 = struct.pack('<6h', 10, 50, -30, -32768, -32768, 0)
    row3 = struct.pack('<6h', 10, 50, -30, 100, 5, 0)
    raw.extend(telemetry_store.pack_brt1_chunk(0x04, row2 + row3))
    # Row 4: recovery 0x03 keyframe restoring Speed and Wetness
    raw.extend(telemetry_store.pack_brt1_chunk(0x03, struct.pack('<6d', 0.04, 12.0, 18.8, 16.0, 0.08, 2.0)))
    # Row 5: single-sample 0x04 after recovery
    raw.extend(telemetry_store.pack_brt1_chunk(0x04, struct.pack('<6h', 10, 10, 10, 10, 2, 0)))
    # Trailing partial chunk (truncated mid-write, no EOS)
    raw.extend(b'\x20\x00\x04\x01\x02\x03')

    seg_path.write_bytes(bytes(raw))

    h_meta, h_names, h_scales, h_dt = telemetry_store.read_brt1_segment_header(str(seg_path))
    assert h_meta['Driver name'] == 'Driver A'
    assert h_names == ['Time', 'x', 'z', 'Speed', 'Avg Track Wetness', 'Lap']
    assert h_scales['x'] == pytest.approx(0.01)
    assert h_dt.hour == 18 and h_dt.minute == 30 and h_dt.second == 36

    _, full_names, _, full_cols, _ = telemetry_store.read_brt1_segment(str(seg_path))
    assert full_names == h_names
    assert len(full_cols['Time']) == 6
    assert np.allclose(full_cols['Time'], [0.0, 0.01, 0.02, 0.03, 0.04, 0.05], atol=1e-6)
    assert np.allclose(full_cols['x'], [10.0, 10.5, 11.0, 11.5, 12.0, 12.1], atol=1e-6)
    assert full_cols['Speed'][0] == pytest.approx(15.0)
    assert full_cols['Speed'][1] == pytest.approx(15.25)
    assert np.isnan(full_cols['Speed'][2])
    assert np.isnan(full_cols['Speed'][3])
    assert full_cols['Speed'][4] == pytest.approx(16.0)
    assert full_cols['Speed'][5] == pytest.approx(16.1)
    assert np.isnan(full_cols['Avg Track Wetness'][2])
    assert np.isnan(full_cols['Avg Track Wetness'][3])
    assert full_cols['Avg Track Wetness'][5] == pytest.approx(0.082)

    _, sel_names, sel_scales, sel_cols, _ = telemetry_store.read_brt1_segment(
        str(seg_path), requested_channels={'x', 'z'}
    )
    assert sel_names == ['Time', 'x', 'z']
    assert set(sel_scales.keys()) == {'Time', 'x', 'z'}
    assert set(sel_cols.keys()) == {'Time', 'x', 'z'}
    assert np.allclose(sel_cols['Time'], full_cols['Time'], atol=1e-12)
    np.testing.assert_allclose(sel_cols['x'], full_cols['x'], atol=1e-12)
    np.testing.assert_allclose(sel_cols['z'], full_cols['z'], atol=1e-12)


def test_track_lap_indexing_v2_provenance_and_staleness() -> None:
    """Verify track_lap_indexing is bumped to v2 and marks v1 manifests stale."""
    n = 12
    t_arr = np.linspace(0.0, 1.1, n, dtype=np.float64)
    lat_arr = np.full(n, 53.0, dtype=np.float64)
    lon_arr = np.linspace(-0.66, -0.659, n, dtype=np.float64)
    track_info: dict[str, Any] = {
        'track_name': 'Synthetic Track',
        'lap_length': 100.0,
        'center_line': [
            {'lat': 53.0, 'lon': -0.66, 'dist': 0.0},
            {'lat': 53.0, 'lon': -0.659, 'dist': 60.0},
            {'lat': 53.0004, 'lon': -0.6595, 'dist': 80.0},
        ],
    }
    prim_cols = {'Time': t_arr, 'Latitude': lat_arr, 'Longitude': lon_arr}
    meta: dict[str, Any] = {'league': 'kartsim', 'track_name': 'Synthetic Track'}

    d_cols, _, _, provenance = telemetry_calculators.compute_derived_columns_and_laps(
        primary_cols=prim_cols,
        metadata=meta,
        track_info=track_info,
    )
    assert provenance['track_lap_indexing']['version'] == 2
    assert 'Lap' in d_cols and 'Lap Distance' in d_cols

    derived_man = {'row_count': n, 'calculators': provenance}
    assert telemetry_calculators.is_derived_manifest_fresh(derived_man, n, meta, track_info, {})

    stale_man = {
        'row_count': n,
        'calculators': {
            **provenance,
            'track_lap_indexing': {
                **provenance['track_lap_indexing'],
                'version': 1,
            },
        },
    }
    assert not telemetry_calculators.is_derived_manifest_fresh(stale_man, n, meta, track_info, {})
