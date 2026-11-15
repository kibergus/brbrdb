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

import json
import math
from pathlib import Path
import struct
from typing import Any
from unittest.mock import MagicMock, patch

import brotli  # type: ignore[import-untyped]
import numpy as np
import pandas as pd
import pytest

import _telemetry_native
import app as flask_app
from mcp_server import image_tools, server as mcp_server
import telemetry_brtc
import telemetry_calculators
import telemetry_store
from utils import compact_sessions, compaction_daemon, recompute_channels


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
        # Bin i=1 (t=0.01s, bin [0.005, 0.015)) has samples [506, 508, 510, 512, 539] -> mean = 515.0 (NOT 510.0!)
        assert live_dl['data']['EEG'][1] == pytest.approx(515.0, abs=0.01)
        # During ECG mode (i=15, t=0.15s): ECG == 0.0 and EEG is None (not bridged)
        assert live_dl['data']['ECG'][15] == pytest.approx(0.0, abs=0.01)
        assert live_dl['data']['EEG'][15] is None
        # During EMG mode (i=25, t=0.25s): 5 samples [300,310,320,330,340] -> mean == 320.0
        assert live_dl['data']['EMG'][25] == pytest.approx(320.0, abs=0.01)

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
        # First sliced row is i=1 (start_m=2.0 -> t=0.01s): bin mean 515.0
        assert payload['data']['EEG'][0] == pytest.approx(515.0, abs=0.01)
        # Middle rows (0.11s..0.29s) stay None despite EEG resuming at 600.0 in [0.30s..0.39s]!
        idx_t015 = payload['data']['Time'].index(round(72000.15, 4))
        assert payload['data']['EEG'][idx_t015] is None
        assert payload['data']['ECG'][idx_t015] == pytest.approx(0.0, abs=0.01)
        idx_t035 = payload['data']['Time'].index(round(72000.35, 4))
        assert payload['data']['EEG'][idx_t035] == pytest.approx(600.0, abs=0.01)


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
        {'name': 'Cam Pos X', 'scale': 0.001},
        {'name': 'Cam Pos Y', 'scale': 0.001},
        {'name': 'Cam Pos Z', 'scale': 0.001},
        {'name': 'Cam Quat X', 'scale': 0.0001},
        {'name': 'Cam Quat Y', 'scale': 0.0001},
        {'name': 'Cam Quat Z', 'scale': 0.0001},
        {'name': 'Cam Quat W', 'scale': 0.0001},
    ]
    rows_68 = [
        [0.00, 51.31000, 0.50000, 30.0, 1.0, 0.0, 10.000, 1.500, -5.000, 0.0, 0.0, 0.0, 1.0],
        # mCameraType > 2 -> all 7 camera channels emit NaN (-32768 sentinel in 0x04 delta)
        [0.01, 51.31001, 0.50001, 31.0, 1.0, 2.0, math.nan, math.nan, math.nan, math.nan, math.nan, math.nan, math.nan],
        # Switch back to driving camera -> automatic 0x03 Baseline keyframe, Cam Quat X/Y/Z all 0.0!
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
    for cam_col in ('Cam Pos X', 'Cam Pos Y', 'Cam Pos Z', 'Cam Quat X', 'Cam Quat Y', 'Cam Quat Z', 'Cam Quat W'):
        assert prim_man['columns'][cam_col]['has_data'] is True

    prim_cols = telemetry_brtc.read_brtc_columns(str(tel_dir / f'{stem_68}.primary.brtc'), manifest=prim_man)
    assert np.isnan(prim_cols['Cam Pos X'][1])
    assert np.isnan(prim_cols['Cam Quat W'][1])
    assert prim_cols['Cam Pos X'][2] == pytest.approx(1.234, abs=1e-3)
    assert prim_cols['Cam Quat X'][2] == pytest.approx(0.0, abs=1e-4)
    assert prim_cols['Cam Quat W'][2] == pytest.approx(1.0, abs=1e-4)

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
        for c_name in ('Cam Pos X', 'Cam Pos Y', 'Cam Pos Z', 'Cam Quat X', 'Cam Quat Y', 'Cam Quat Z', 'Cam Quat W'):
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
        idx_cpx = header_cols.index('Cam Pos X')
        idx_cqw = header_cols.index('Cam Quat W')
        row1_cells = csv_lines[-3].split(',')
        row2_cells = csv_lines[-2].split(',')
        assert row1_cells[idx_cpx] == ''
        assert row1_cells[idx_cqw] == ''
        assert row2_cells[idx_cpx] == '1.234'
        assert row2_cells[idx_cqw] == '1.000000'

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
                        'channels': ['Cam Pos X', 'Cam Quat X', 'Cam Quat W'],
                    },
                },
            },
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        )
        assert resp_mcp.status_code == 200
        mcp_payload = json.loads(resp_mcp.get_json()['result']['content'][0]['text'])
        assert mcp_payload['camera_projection'] == {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}
        assert mcp_payload['data']['Cam Pos X'][1] is None
        assert mcp_payload['data']['Cam Pos X'][2] == pytest.approx(1.234, abs=1e-3)
        assert mcp_payload['data']['Cam Quat W'][2] == pytest.approx(1.0, abs=1e-4)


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
            assert raw_payload['aux_stream'] == stream_name
            for rc in req_cols:
                assert rc in raw_payload['columns']
