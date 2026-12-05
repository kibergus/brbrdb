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

from collections.abc import Iterator
import contextlib
from dataclasses import dataclass
import datetime as dt
import io
import json
import math
from pathlib import Path
import struct
from typing import Any
from unittest.mock import patch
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


REMOTE_ADDR = '192.168.1.100'


@dataclass
class _FakeSession:
    session_id: str
    date: str
    track_name: str
    league: str
    class_name: list[str]
    meeting_dir: str
    meeting_folder: str
    session_name: str = 'Practice'
    short_name: str = 'Practice'
    camera_projection: dict[str, Any] | None = None


def _std_primary_channels(time_scale: float = 0.001) -> list[dict[str, Any]]:
    return [
        {'name': 'Time', 'scale': time_scale},
        {'name': 'Latitude', 'scale': 1e-7},
        {'name': 'Longitude', 'scale': 1e-7},
        {'name': 'Speed', 'scale': 0.01},
        {'name': 'Lap', 'scale': 1.0},
        {'name': 'Lap Distance', 'scale': 0.01},
    ]


def _load_npz_from_receipt(client: Any, receipt: dict[str, Any]) -> Any:
    assert 'data' not in receipt
    assert receipt.get('schema') == 'brbr.telemetry_npz.v1'
    parsed = urlsplit(str(receipt['npz_url']))
    target = f'{parsed.path}?{parsed.query}' if parsed.query else parsed.path
    resp = client.get(target, environ_base={'REMOTE_ADDR': REMOTE_ADDR})
    assert resp.status_code == 200
    assert resp.headers.get('Content-Type') == 'application/x-npz'
    return np.load(io.BytesIO(resp.data), allow_pickle=False)


def _pack_brt1_stream(
    metadata: dict[str, Any],
    channels: list[dict[str, Any]],
    rows: list[list[float]],
    *,
    include_eos: bool = True,
    batch_size: int = 1,
    compress: bool = False,
) -> bytes:
    """Build a valid raw (or brotli-compressed, optionally batched) BRT1 binary stream."""
    out = bytearray()
    out.extend(telemetry_store.pack_brt1_chunk(0x01, b'BRT1'))
    meta_bytes = json.dumps({'metadata': metadata, 'channels': channels}).encode('utf-8')
    out.extend(telemetry_store.pack_brt1_chunk(0x02, meta_bytes))

    m = len(channels)
    scales = [float(c['scale']) for c in channels]
    current: list[float] | None = None
    delta_buf = bytearray()
    in_batch = 0

    def _flush_deltas() -> None:
        nonlocal in_batch
        if delta_buf:
            out.extend(telemetry_store.pack_brt1_chunk(0x04, bytes(delta_buf)))
            delta_buf.clear()
            in_batch = 0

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
            _flush_deltas()
            out.extend(telemetry_store.pack_brt1_chunk(0x03, struct.pack(f'<{m}d', *row)))
            current = list(row)
        else:
            assert current is not None
            delta_buf.extend(struct.pack(f'<{m}h', *deltas))
            in_batch += 1
            for j in range(m):
                if deltas[j] == -32768:
                    current[j] = math.nan
                else:
                    current[j] += deltas[j] * scales[j]
            if in_batch >= batch_size:
                _flush_deltas()

    _flush_deltas()
    if include_eos:
        out.extend(telemetry_store.pack_brt1_chunk(0xFF, b''))
    raw_bytes = bytes(out)
    return brotli.compress(raw_bytes, quality=4, lgwin=22) if compress else raw_bytes


def _post_stream(client: Any, data: bytes, api_key: str, *, compressed: bool = False) -> Any:
    headers = {'X-API-Key': api_key}
    if compressed:
        headers['Content-Encoding'] = 'br'
    return client.post('/api/upload/stream', data=data, headers=headers, environ_base={'REMOTE_ADDR': REMOTE_ADDR})


@contextlib.contextmanager
def _patch_upload_env(
    tmp_path: Path,
    mock_keys: dict[str, Any],
    populate_ret: str | None = None,
) -> Iterator[None]:
    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('upload_handlers.DATA_DIR', str(tmp_path)),
        patch('upload_handlers.db.get_track', return_value={}),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
        patch('upload_handlers.populate_db.populate_single_session', return_value=populate_ret)
        if populate_ret is not None
        else contextlib.nullcontext(),
    ):
        yield


@contextlib.contextmanager
def _patch_mcp_env(
    mock_keys: dict[str, Any],
    sessions: list[_FakeSession],
    drivers: list[str],
    track_info: dict[str, Any],
) -> Iterator[None]:
    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('race_db.RaceDB.find_sessions', return_value=sessions),
        patch('race_db.RaceDB.get_session_drivers', return_value=drivers),
        patch('race_db.RaceDB.get_track', return_value=track_info),
        patch('race_db.RaceDB.load', return_value=pd.DataFrame()),
    ):
        yield


def _call_mcp_telemetry_npz(
    client: Any,
    api_key: str,
    arguments: dict[str, Any],
    req_id: int = 99,
) -> tuple[dict[str, Any], Any]:
    resp = client.post(
        '/api/mcp',
        headers={'X-API-Key': api_key},
        json={'jsonrpc': '2.0', 'id': req_id, 'method': 'tools/call', 'params': {
            'name': 'get_telemetry_data',
            'arguments': arguments,
        }},
        environ_base={'REMOTE_ADDR': REMOTE_ADDR},
    )
    assert resp.status_code == 200
    payload = json.loads(resp.get_json()['result']['content'][0]['text'])
    return payload, _load_npz_from_receipt(client, payload)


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

    # Construct two-block payload with distinct scales (0.25 and 0.007) to verify strict header scale decoding
    b1 = struct.pack('<ddI', 100.0, 0.25, 3) + struct.pack('<3h', 0, 4, -2)
    b2 = struct.pack('<ddI', -50.0, 0.007, 3) + struct.pack('<3h', 0, 100, -32768)
    dec_custom = _telemetry_native.decode_channel_blocks(brotli.compress(b1 + b2, quality=4))
    assert len(dec_custom) == 6
    assert np.allclose(dec_custom[:5], [100.0, 101.0, 100.5, -50.0, -49.3], atol=1e-9)
    assert np.isnan(dec_custom[5])


def test_brtc_container_zero_copy_post_processing_and_validation(tmp_path: Path) -> None:
    """Verify .brtc atomic creation, zero-copy serving, post-processing, manifest validation, and metadata helpers."""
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
    assert telemetry_brtc.resolve_column_name(manifest, 'throttle') == 'Throttle'
    assert telemetry_brtc.resolve_column_name(manifest, 'missing') is None

    # Zero-copy pass-through: served bytes for Throttle equal exact raw file slice bytes
    th_meta = manifest['columns']['Throttle']
    with open(brtc_file, 'rb') as f:
        f.seek(int(th_meta['offset']))
        disk_slice = f.read(int(th_meta['length']))
    assert telemetry_brtc.serve_brtc_column(brtc_file, 'Throttle', is_speed=False, should_smooth=False) == disk_slice

    # Speed post-processing (* 3.6 m/s -> km/h) & KartSim 5-sample smoothing
    served_speed = telemetry_brtc.serve_brtc_column(brtc_file, 'Speed', is_speed=True, should_smooth=False)
    assert served_speed is not None
    assert np.allclose(_telemetry_native.decode_channel_blocks(served_speed), cols['Speed'] * 3.6, atol=1e-3)

    served_glat = telemetry_brtc.serve_brtc_column(brtc_file, 'GForceLat', is_speed=False, should_smooth=True)
    assert served_glat is not None
    assert np.allclose(_telemetry_native.decode_channel_blocks(served_glat), [2.0, 2.5, 3.0, 3.5, 4.0], atol=1e-3)

    # Missing channels and empty 0-row containers
    assert telemetry_brtc.read_brtc_column(brtc_file, 'Missing') is None
    assert telemetry_brtc.read_brtc_columns(brtc_file, ['Missing']) == {}
    assert telemetry_brtc.serve_brtc_column(brtc_file, 'Missing') is None

    with pytest.raises(ValueError, match='expected 2'):
        telemetry_brtc.write_brtc(str(tmp_path / 'mismatch.brtc'), {
            'Time': np.array([0.0, 1.0]),
            'Speed': np.array([1.0]),
        })

    empty_brtc = str(tmp_path / 'empty.brtc')
    empty_man = telemetry_brtc.write_brtc(empty_brtc, {'Time': np.zeros(0), 'Speed': np.zeros(0)})
    assert empty_man['row_count'] == 0 and empty_man['columns']['Speed']['has_data'] is False
    empty_sp = telemetry_brtc.read_brtc_column(empty_brtc, 'Speed')
    assert empty_sp is not None and len(empty_sp) == 0

    # Manifest corruption / version validation errors
    for fname, raw_bytes, err_match in (
        ('short.brtc', b'tiny', 'too small'),
        ('bad_magic.brtc', b'XXXX\x01\x00\x00\x00' + b'\x00' * 16, 'header magic'),
        ('bad_ver.brtc', b'BRTC\x02\x00\x00\x00' + b'\x00' * 16, 'Unsupported .brtc version'),
        ('bad_footer.brtc', telemetry_brtc.BRTC_HEADER + b'\x00' * 16, 'footer magic'),
        ('bad_bounds.brtc', telemetry_brtc.BRTC_HEADER + struct.pack('<QI4s', 9999, 10, b'BRTC'), 'Corrupt'),
        (
            'bad_brotli.brtc',
            telemetry_brtc.BRTC_HEADER + b'not-brotli' + struct.pack('<QI4s', 8, 10, b'BRTC'),
            'Corrupt',
        ),
    ):
        bad_p = tmp_path / fname
        bad_p.write_bytes(raw_bytes)
        with pytest.raises(ValueError, match=err_match):
            telemetry_brtc.read_brtc_manifest(str(bad_p))

    bad_col_specs: dict[str, dict[str, int]] = {
        'BadOffset': {'offset': 0, 'length': 4},
        'BadLen': {'offset': 8, 'length': 999999},
    }
    for col_spec in bad_col_specs.values():
        bad_m: dict[str, Any] = {'columns': {'Speed': col_spec}, 'column_order': ['Speed']}
        with pytest.raises(ValueError, match='Corrupt .brtc column bounds'):
            telemetry_brtc.read_brtc_column(brtc_file, 'Speed', manifest=bad_m)
        with pytest.raises(ValueError, match='Corrupt .brtc column bounds'):
            telemetry_brtc.read_brtc_columns(brtc_file, ['Speed'], manifest=bad_m)
        with pytest.raises(ValueError, match='Corrupt .brtc column bounds'):
            telemetry_brtc.serve_brtc_column(brtc_file, 'Speed', manifest=bad_m)

    # Pure sample-rate and camera_projection helpers
    assert telemetry_brtc.estimate_sample_rate_hz(np.array([1.0])) is None
    assert telemetry_brtc.estimate_sample_rate_hz(np.array([0.0, 0.01, 0.02, 0.03])) == pytest.approx(100.0)
    assert telemetry_brtc.parse_resolution_px([1920, 1080]) == [1920, 1080]
    assert telemetry_brtc.parse_resolution_px('1280, 720') == [1280, 720]
    for bad_res in ([True, 1080], '0x720', 'bad', [100.5, 200]):
        assert telemetry_brtc.parse_resolution_px(bad_res) is None
    assert telemetry_brtc.normalize_camera_projection('{"vfov_deg": 55, "resolution_px": "1920x1080"}') == {
        'vfov_deg': 55.0, 'resolution_px': [1920, 1080],
    }
    assert telemetry_brtc.normalize_camera_projection({'vfov_deg': 200.0, 'resolution_px': 'bad'}) is None


def test_stream_upload_reconnects_aux_streams_ephemeral_serving_and_compaction(tmp_path: Path) -> None:
    """End-to-end test: aux-before-primary, primary reconnect overlap pruning, live serving, and 10m compaction."""
    client = flask_app.app.test_client()
    mock_keys = {
        'test_key': {'upload_sessions': {'drivers': ['Driver A'], 'leagues': ['*']}, 'see_telemetry': True}
    }
    base_meta = {
        'Track name': 'Rowrah', 'Date': '2026-05-10', 'Time': '14:30:00',
        'Driver name': 'Driver A', 'League': 'kartsim', 'Class': 'cadet',
        'Session': 'Practice', 'Session ID': '14_30_practice',
    }

    # Reject invalid stream name ("primary" explicitly forbidden)
    bad_bytes = _pack_brt1_stream(
        dict(base_meta, stream='primary'),
        [{'name': 'Time', 'scale': 0.001}, {'name': 'Speed', 'scale': 0.01}],
        [[0.0, 10.0]],
    )
    with patch('auth.load_keys', return_value=mock_keys), patch('upload_handlers.DATA_DIR', str(tmp_path)):
        assert _post_stream(client, bad_bytes, 'test_key').status_code == 400

    # Upload aux BEFORE primary (with 15s gap between 1.0s and 16.0s), then two overlapping primary segments
    eeg_bytes = _pack_brt1_stream(
        dict(base_meta, stream='eeg_muse'),
        [{'name': 'Time', 'scale': 0.001}, {'name': 'AlphaPower', 'scale': 0.01}],
        [[0.0, 10.0], [0.5, 20.0], [1.0, 30.0], [16.0, 70.0], [17.0, 80.0]],
    )
    prim_ch = _std_primary_channels()
    prim_rows_1 = [
        [0.0, 54.55100, -3.44200, 10.0, 1.0, 0.0],
        [0.5, 54.55105, -3.44205, 12.0, 1.0, 10.0],
        [1.0, 54.55110, -3.44210, 99.0, 1.0, 20.0],  # Pruned by segment 2 reconnecting at t=0.75s
    ]
    prim_rows_2 = [
        [0.75, 54.55108, -3.44208, 14.0, 1.0, 15.0],
        [8.0, 54.55120, -3.44220, 16.0, 1.0, 50.0],
        [16.5, 54.55130, -3.44230, 18.0, 1.0, 90.0],
    ]
    with _patch_upload_env(tmp_path, mock_keys, populate_ret='sess_1430'):
        assert _post_stream(client, eeg_bytes, 'test_key').status_code == 200
        assert _post_stream(
            client, _pack_brt1_stream(base_meta, prim_ch, prim_rows_1, include_eos=False), 'test_key'
        ).status_code == 200
        assert _post_stream(
            client, _pack_brt1_stream(dict(base_meta, stream=''), prim_ch, prim_rows_2), 'test_key'
        ).status_code == 200

    meeting_dir = tmp_path / 'kartsim' / 'cadet' / '2026_05_10_rowrah'
    tel_dir = meeting_dir / 'telemetry'
    stem = '14_30_practice_driver_a'
    assert list(tel_dir.glob('*.csv')) == []
    assert (tel_dir / f'{stem}.active' / '_primary').is_dir()
    assert (tel_dir / f'{stem}.active' / 'aux_eeg_muse').is_dir()

    mock_session = _FakeSession(
        session_id='14_30_practice', session_name='14:30 Practice', date='2026-05-10',
        track_name='Rowrah', league='kartsim', class_name=['cadet'],
        meeting_dir=str(meeting_dir), meeting_folder=meeting_dir.name,
    )
    base_q = 'league=kartsim&class_name=cadet&date=2026-05-10&track=Rowrah'
    with (
        patch('location_handlers.auth.get_current_acl', return_value={'see_telemetry': True}),
        patch('location_handlers.auth.can_see_telemetry', return_value=True),
        patch('location_handlers.db.find_sessions', return_value=[mock_session]),
        patch('location_handlers.db.load', return_value=pd.DataFrame()),
        patch('location_handlers.db.get_track', return_value={'sector_end': [], 'turns': []}),
        patch('location_handlers.plot_handlers.get_hero_names', return_value=[]),
    ):
        resp_meta = client.get(f'/api/telemetry?{base_q}')
        assert resp_meta.status_code == 200
        assert 'AlphaPower' in resp_meta.get_json()[0]['columns']

        resp_sp = client.get(f'/api/telemetry/channel?{base_q}&session_id=14_30_practice&channel=Speed')
        assert resp_sp.status_code == 200
        assert np.allclose(_telemetry_native.decode_channel_blocks(resp_sp.data), [36.0, 43.2, 50.4, 57.6, 64.8], atol=0.1)  # noqa: E501

        resp_eeg = client.get(f'/api/telemetry/channel?{base_q}&session_id=14_30_practice&channel=AlphaPower')
        assert resp_eeg.status_code == 200
        dec_eeg = _telemetry_native.decode_channel_blocks(resp_eeg.data)
        assert len(dec_eeg) == 5
        assert np.allclose(dec_eeg[:3], [10.0, 20.0, 25.0], atol=0.1)
        assert np.isnan(dec_eeg[3]) and dec_eeg[4] == pytest.approx(75.0, abs=0.1)

        resp_exp = client.get(f'/api/telemetry/export_csv?{base_q}&session_id=14_30_practice')
        assert resp_exp.status_code == 200 and 'AlphaPower' in resp_exp.get_data(as_text=True)
        assert list(tel_dir.glob('*.csv')) == []

    # Compaction daemon respects 10-minute (600s) inactivity window
    now_ts = compaction_daemon.newest_mtime_in_active_dir(str(tel_dir / f'{stem}.active'))
    assert now_ts is not None
    assert compaction_daemon.scan_and_compact_idle_sessions(str(tmp_path), idle_seconds=600.0, now=now_ts + 300.0) == 0
    assert (tel_dir / f'{stem}.active').is_dir() and not (tel_dir / f'{stem}.primary.brtc').exists()

    assert compaction_daemon.scan_and_compact_idle_sessions(str(tmp_path), idle_seconds=600.0, now=now_ts + 601.0) == 1
    assert not (tel_dir / f'{stem}.active').exists()
    assert (tel_dir / f'{stem}.primary.brtc').exists()
    assert (tel_dir / f'{stem}.derived.brtc').exists()
    assert telemetry_brtc.read_brtc_manifest(str(tel_dir / f'{stem}.aux.eeg_muse.brtc'))['row_count'] == 5

    mcp_laps = image_tools.extract_raw_lap_data(str(tel_dir / f'{stem}.csv'), [1], ['Speed', 'AlphaPower'])
    assert len(mcp_laps[1]['Speed']) == 5 and mcp_laps[1]['Speed'][0] == pytest.approx(10.0, abs=0.05)


def test_archive_csv_compaction_deletes_csv_and_recomputes_stale_derived(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify compact_sessions migrates + deletes legacy .csv and recompute_channels refreshes stale .derived.brtc."""
    tel_dir = tmp_path / 'club100' / 'cadet' / '2026_08_29_lydd' / 'telemetry'
    tel_dir.mkdir(parents=True)
    stem = '14_59_practice_driver_a'
    csv_file = tel_dir / f'{stem}.csv'
    csv_file.write_text(
        'Format,RaceTools CSV\nTrack name,Lydd\nDate,2026-08-29\nTime,14:59:00\n'
        'Driver name,Driver A\nLeague,club100\nClass,cadet\nSession,Practice\n'
        'Distance to rear axle,0.45\n\n'
        'Record,Time,Latitude,Longitude,Speed,Lap,Lap Distance,Yaw Rate,GForceLat\n'
        '1,2026-08-29T14:59:00.000Z,50.95000,0.90000,18.0,1,0.0,10.0,0.5\n'
        '2,2026-08-29T14:59:00.100Z,50.95010,0.90010,18.5,1,1.8,12.0,0.6\n'
        '3,2026-08-29T14:59:00.200Z,50.95020,0.90020,19.0,1,3.7,14.0,0.7\n',
        encoding='utf-8',
    )

    with patch('telemetry_store.db.get_track', return_value={}):
        matched, compacted = compact_sessions.compact_archive(str(tmp_path), dry_run=False, keep_csv=False)
        assert (matched, compacted) == (1, 1) and not csv_file.exists()
        prim_p, deriv_p = tel_dir / f'{stem}.primary.brtc', tel_dir / f'{stem}.derived.brtc'
        assert prim_p.exists() and deriv_p.exists()

        d_man_1 = telemetry_brtc.read_brtc_manifest(str(deriv_p))
        assert 'Slip Angle Rear' in d_man_1['columns'] and d_man_1['calculators']['gyro_rear_slip']['version'] == 1
        assert recompute_channels.recompute_archive_derived(str(tmp_path), force=False) == (1, 0)

        orig_calc = next(c for c in telemetry_calculators.CALCULATOR_REGISTRY if c.name == 'gyro_rear_slip')
        bumped = telemetry_calculators.RegisteredCalculator(
            name=orig_calc.name, version=orig_calc.version + 1, deps_fn=orig_calc.deps_fn, compute_fn=orig_calc.compute_fn,  # noqa: E501
        )
        monkeypatch.setattr(telemetry_calculators, 'CALCULATOR_REGISTRY', [
            bumped if c.name == 'gyro_rear_slip' else c for c in telemetry_calculators.CALCULATOR_REGISTRY
        ])

        prim_mtime_before = prim_p.stat().st_mtime_ns
        assert recompute_channels.recompute_archive_derived(str(tmp_path), force=False) == (1, 1)
        assert prim_p.stat().st_mtime_ns == prim_mtime_before
        assert telemetry_brtc.read_brtc_manifest(str(deriv_p))['calculators']['gyro_rear_slip']['version'] == orig_calc.version + 1  # noqa: E501


def test_legacy_csv_archive_edge_cases(tmp_path: Path) -> None:
    """Verify synthetic sim row dates, unresolved x/z origins keeping baked GPS, and empty CSV stubs."""
    tel_dir = tmp_path / 'acevo' / 'f1' / '2026_11_11_mod_track' / 'telemetry'
    tel_dir.mkdir(parents=True)

    sim_stem, empty_stem = '17_20_practice_driver_a', '18_00_practice_driver_b'
    sim_csv, empty_csv = tel_dir / f'{sim_stem}.csv', tel_dir / f'{empty_stem}.csv'
    sim_csv.write_text(
        'Format,RaceTools CSV\nTrack name,Unregistered Mod Circuit\nDate,2026-11-11\n'
        'Time,17:20:00\nDriver name,Driver A\nLeague,acevo\nClass,f1\nSession,Practice\n\n'
        'Record,Time,x,z,Latitude,Longitude,Speed,Lap,Lap Distance\n'
        '1,2083-09-21T17:20:01.407Z,100.0,200.0,44.3439,11.7167,50.0,1,10.0\n'
        '2,2083-09-21T17:20:01.507Z,105.0,202.0,44.3440,11.7168,51.0,1,15.0\n',
        encoding='utf-8',
    )
    empty_csv.write_text(
        'Format,RaceTools CSV\nTrack name,Monza\nDate,2026-11-11\nTime,18:00:00\n'
        'Driver name,Driver B\nLeague,kartsim\nClass,cadet\nSession,Practice\n\n',
        encoding='utf-8',
    )

    with patch('telemetry_store.db.get_track', return_value={}):
        assert compact_sessions.compact_archive(str(tmp_path), dry_run=False, keep_csv=False) == (2, 2)
        assert not sim_csv.exists() and not empty_csv.exists()

        sim_man = telemetry_brtc.read_brtc_manifest(str(tel_dir / f'{sim_stem}.primary.brtc'))
        assert sim_man['metadata']['session_start_date'] == '2026-11-11'
        assert {'Latitude', 'Longitude'}.issubset(sim_man['columns'])
        t_col = telemetry_brtc.read_brtc_column(str(tel_dir / f'{sim_stem}.primary.brtc'), 'Time')
        assert t_col is not None and np.allclose(t_col, [62401.407, 62401.507], atol=1e-3)

        assert telemetry_store.extract_driver_name(str(tel_dir), empty_stem) == 'Driver B'
        assert telemetry_store.load_session_laps_and_columns(str(tel_dir), empty_stem) == ([], [], 'Driver B')
        assert compact_sessions.compact_archive(str(tmp_path), dry_run=True)[0] == 0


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
        'Track name': 'Spa-Francorchamps', 'Date': '2026-11-11', 'Time': '20:00:00',
        'Driver name': 'Max', 'League': 'acevo', 'Class': 'GT3',
        'Session': 'Practice', 'Session ID': 'optional-session-id', 'kart_number': '42',
    }
    spiker_meta = dict(prim_meta, stream='spikerbit')
    prim_rows = [
        [round(i * 0.01, 4), 50.4372 + i * 1e-5, 5.9714 + i * 1e-5, 40.0 + i * 0.5, 1.0, float(i * 2.0)]
        for i in range(40)
    ]

    # Asymmetric +25 spike at k=7 (t=0.014s) inside bin [0.005, 0.015) makes 5-sample bin mean 515.0 != 510.0
    eeg_seg1 = [[round(k * 0.002, 4), float(500 + (k // 5) * 10 + (k % 5) * 2 + (25 if k == 7 else 0))] for k in range(50)]  # noqa: E501
    ecg_seg2 = [[round(0.100 + k * 0.002, 4), 0.0] for k in range(50)]
    emg_seg3 = [[round(0.200 + k * 0.002, 4), float(300 + (k % 5) * 10)] for k in range(50)]
    eeg_seg4 = [[round(0.300 + k * 0.002, 4), 600.0] for k in range(50)]

    def _pack_spiker(ch: str, rows: list[list[float]]) -> bytes:
        return _pack_brt1_stream(
            spiker_meta, [{'name': 'Time', 'scale': 0.0001}, {'name': ch, 'scale': 1.0}],
            rows, batch_size=10, compress=True,
        )

    with _patch_upload_env(tmp_path, mock_keys, populate_ret='optional_session_id'):
        assert _post_stream(
            client, _pack_brt1_stream(prim_meta, _std_primary_channels(0.0001), prim_rows, compress=True),
            'spiker_key', compressed=True,
        ).status_code == 200
        for ch_name, seg_rows in (('EEG', eeg_seg1), ('ECG', ecg_seg2), ('EMG', emg_seg3)):
            assert _post_stream(client, _pack_spiker(ch_name, seg_rows), 'spiker_key', compressed=True).status_code == 200  # noqa: E501

    meeting_dir = tmp_path / 'acevo' / 'gt3' / '2026_11_11_spa_francorchamps'
    tel_dir = meeting_dir / 'telemetry'
    stem = 'optional_session_id_max'
    assert (tel_dir / f'{stem}.active' / 'aux_spikerbit').is_dir()

    mock_session = _FakeSession(
        session_id='optional_session_id', date='2026-11-11', track_name='Spa-Francorchamps',
        league='acevo', class_name=['gt3'], meeting_dir=str(meeting_dir), meeting_folder=meeting_dir.name,
    )
    track_spa = {'lap_length': 7004.0, 'sector_end': [], 'turns': []}

    with _patch_mcp_env(mock_keys, [mock_session], ['Max'], track_spa):
        sessions_live = json.loads(mcp_server.list_sessions(track='Spa-Francorchamps', date='2026-11-11'))
        assert len(sessions_live) == 1 and {'EEG', 'ECG', 'EMG'}.issubset(sessions_live[0]['telemetry_channels'])
        live_dl = mcp_server.get_telemetry_data(
            session_id='optional_session_id', track='Spa-Francorchamps', date='2026-11-11',
            channels=['Speed', 'EEG', 'ECG', 'EMG'],
        )
        assert live_dl['sample_rate_hz'] == pytest.approx(100.0, abs=0.1) and live_dl['row_count'] == 40
        live_npz = _load_npz_from_receipt(client, live_dl)
        assert float(live_npz['EEG'][1]) == pytest.approx(515.0, abs=0.01)
        assert float(live_npz['ECG'][15]) == pytest.approx(0.0, abs=0.01) and np.isnan(live_npz['EEG'][15])
        assert float(live_npz['EMG'][25]) == pytest.approx(320.0, abs=0.01)

    with patch('telemetry_store.db.get_track', return_value={}):
        assert telemetry_store.compact_driver_session(str(tel_dir), stem) is True

    aux_brtc = tel_dir / f'{stem}.aux.spikerbit.brtc'
    aux_man_1 = telemetry_brtc.read_brtc_manifest(str(aux_brtc))
    assert aux_man_1['row_count'] == 150 and aux_man_1['columns']['ECG']['has_data'] is True

    # Upload 4th segment (switching back to EEG) and re-compact
    with _patch_upload_env(tmp_path, mock_keys):
        assert _post_stream(client, _pack_spiker('EEG', eeg_seg4), 'spiker_key', compressed=True).status_code == 200
    with patch('telemetry_store.db.get_track', return_value={}):
        assert telemetry_store.compact_driver_session(str(tel_dir), stem) is True

    aux_man_2 = telemetry_brtc.read_brtc_manifest(str(aux_brtc))
    assert aux_man_2['row_count'] == 200
    assert all(aux_man_2['columns'][ch]['preferred_scale'] == pytest.approx(1.0) for ch in ('EEG', 'ECG', 'EMG'))
    raw_aux_cols = telemetry_brtc.read_brtc_columns(str(aux_brtc), manifest=aux_man_2)
    assert np.allclose(raw_aux_cols['EEG'][:50], [r[1] for r in eeg_seg1], atol=1e-6)
    assert np.all(np.isnan(raw_aux_cols['EEG'][50:150]))
    assert np.allclose(raw_aux_cols['EEG'][150:200], 600.0, atol=1e-6)

    with _patch_mcp_env(mock_keys, [mock_session], ['Max'], track_spa):
        payload, mcp_npz = _call_mcp_telemetry_npz(client, 'spiker_key', {
            'session_id': 'optional_session_id', 'track': 'Spa-Francorchamps', 'date': '2026-11-11',
            'channels': ['EEG', 'ECG', 'EMG'], 'laps': [1], 'start_m': 2.0, 'end_m': 70.0,
        })
        assert payload['columns'] == ['Time', 'Lap', 'Lap Distance', 'EEG', 'ECG', 'EMG']
        assert float(mcp_npz['EEG'][0]) == pytest.approx(515.0, abs=0.01)
        idx_t015 = int(np.argmin(np.abs(mcp_npz['Time'] - 72000.15)))
        assert float(mcp_npz['Time'][idx_t015]) == pytest.approx(72000.15, abs=1e-4)
        assert np.isnan(mcp_npz['EEG'][idx_t015]) and float(mcp_npz['ECG'][idx_t015]) == pytest.approx(0.0, abs=0.01)
        idx_t035 = int(np.argmin(np.abs(mcp_npz['Time'] - 72000.35)))
        assert float(mcp_npz['EEG'][idx_t035]) == pytest.approx(600.0, abs=0.01)


def test_spikerbit_mid_session_segment_without_session_id_attaches_to_primary(tmp_path: Path) -> None:
    """Verify auxiliary stream without Session ID attaches to ongoing primary session even across minute rollover."""
    client = flask_app.app.test_client()
    mock_keys = {
        'spiker_key': {'upload_sessions': {'leagues': ['acevo'], 'drivers': ['Max']}, 'see_leagues': ['*'], 'see_telemetry': True}  # noqa: E501
    }
    prim_meta = {
        'Track name': 'Spa-Francorchamps', 'Date': '2026-11-11', 'Time': '20:00:00',
        'Driver name': 'Max', 'League': 'acevo', 'Class': 'GT3', 'Session': 'Practice',
    }
    prim_rows = [
        [195.00, 50.4372, 5.9714, 45.0, 1.0, 100.0],
        [195.01, 50.4373, 5.9715, 46.0, 1.0, 100.5],
        [195.02, 50.4374, 5.9716, 47.0, 1.0, 101.0],
    ]
    aux_meta = dict(prim_meta, Time='20:03:15.000', stream='spikerbit')
    aux_rows = [[round(k * 0.002, 4), float(400 + k)] for k in range(15)]

    with _patch_upload_env(tmp_path, mock_keys, populate_ret='2026_11_11_spa_20_00_practice'):
        assert _post_stream(
            client, _pack_brt1_stream(prim_meta, _std_primary_channels(0.0001), prim_rows), 'spiker_key'
        ).status_code == 200
        aux_bytes = _pack_brt1_stream(
            aux_meta, [{'name': 'Time', 'scale': 0.0001}, {'name': 'ECG', 'scale': 1.0}],
            aux_rows, batch_size=10, compress=True,
        )
        assert _post_stream(client, aux_bytes, 'spiker_key', compressed=True).status_code == 200

    tel_dir = tmp_path / 'acevo' / 'gt3' / '2026_11_11_spa_francorchamps' / 'telemetry'
    stem = '20_00_practice_max'
    assert (tel_dir / f'{stem}.active' / 'aux_spikerbit').is_dir()
    cols, _, _ = telemetry_store.read_driver_columns(str(tel_dir), stem, requested_channels=['Time', 'ECG'])
    assert cols['ECG'][1] == pytest.approx(405.0, abs=0.01)


def test_rfactor_camera_pose_and_camera_projection_round_trip(tmp_path: Path) -> None:
    """Verify 68-channel rFactor 2 camera pose, NaN->baseline recovery, 61-ch compat, and camera_projection APIs."""
    client = flask_app.app.test_client()
    mock_keys = {
        'rf_key': {
            'upload_sessions': {'leagues': ['rfactor2'], 'drivers': ['Driver A']},
            'see_leagues': ['*'], 'see_telemetry': True,
        }
    }
    base_meta_68 = {
        'Track name': 'Buckmore Park', 'Date': '2026-11-15', 'Time': '12:30:00',
        'Driver name': 'Driver A', 'League': 'rfactor2', 'Class': '25_ksp_senior_max',
        'Session': 'Practice', 'kart_number': '12',
        'camera_projection': {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]},
    }
    cam_channels = [
        {'name': 'Local Cam Pos X', 'scale': 0.001}, {'name': 'Local Cam Pos Y', 'scale': 0.001},
        {'name': 'Local Cam Pos Z', 'scale': 0.001}, {'name': 'Local Cam Quat X', 'scale': 0.0001},
        {'name': 'Local Cam Quat Y', 'scale': 0.0001}, {'name': 'Local Cam Quat Z', 'scale': 0.0001},
        {'name': 'Local Cam Quat W', 'scale': 0.0001},
    ]
    rows_68 = [
        [0.00, 51.31000, 0.50000, 30.0, 1.0, 0.0, 10.000, 1.500, -5.000, 0.0, 0.0, 0.0, 1.0],
        [0.01, 51.31001, 0.50001, 31.0, 1.0, 2.0] + [math.nan] * 7,
        [0.02, 51.31002, 0.50002, 32.0, 1.0, 4.0, 1.234, 0.567, -8.901, 0.0, 0.0, 0.0, 1.0],
        [0.03, 51.31003, 0.50003, 33.0, 1.0, 6.0, 1.334, 0.577, -8.801, 0.0, 0.0, 0.0, 1.0],
    ]
    base_meta_61 = {
        'Track name': 'Buckmore Park', 'Date': '2026-11-15', 'Time': '13:00:00',
        'Driver name': 'Driver A', 'League': 'rfactor2', 'Class': '25_ksp_senior_max', 'Session': 'Qualifying',
    }
    rows_61 = [[0.00, 51.31000, 0.50000, 30.0, 1.0, 0.0], [0.01, 51.31001, 0.50001, 31.0, 1.0, 2.0]]

    with _patch_upload_env(tmp_path, mock_keys, populate_ret='2026_11_15_buckmore_12_30'):
        assert _post_stream(
            client, _pack_brt1_stream(base_meta_68, _std_primary_channels() + cam_channels, rows_68, compress=True),
            'rf_key', compressed=True,
        ).status_code == 200
        assert _post_stream(
            client, _pack_brt1_stream(base_meta_61, _std_primary_channels(), rows_61, compress=True),
            'rf_key', compressed=True,
        ).status_code == 200

    meeting_dir = tmp_path / 'rfactor2' / 'rotax_senior_max' / '2026_11_15_buckmore_park'
    tel_dir = meeting_dir / 'telemetry'
    stem_68, stem_61 = '12_30_practice_driver_a', '13_00_qualifying_driver_a'
    assert json.loads((meeting_dir / '12_30_practice_metadata.json').read_text(encoding='utf-8'))['camera_projection'] == {  # noqa: E501
        'vfov_deg': 50.0, 'resolution_px': [1920, 1080],
    }

    with patch('telemetry_store.db.get_track', return_value={}):
        assert telemetry_store.compact_driver_session(str(tel_dir), stem_68) is True
        assert telemetry_store.compact_driver_session(str(tel_dir), stem_61) is True

    prim_man = telemetry_brtc.read_brtc_manifest(str(tel_dir / f'{stem_68}.primary.brtc'))
    assert prim_man['metadata']['camera_projection'] == {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}
    assert all(prim_man['columns'][c['name']]['has_data'] is True for c in cam_channels)

    prim_cols = telemetry_brtc.read_brtc_columns(str(tel_dir / f'{stem_68}.primary.brtc'), manifest=prim_man)
    assert np.isnan(prim_cols['Local Cam Pos X'][1]) and np.isnan(prim_cols['Local Cam Quat W'][1])
    assert prim_cols['Local Cam Pos X'][2] == pytest.approx(1.234, abs=1e-3)
    assert prim_cols['Local Cam Quat X'][2] == pytest.approx(0.0, abs=1e-4)
    assert prim_cols['Local Cam Quat W'][2] == pytest.approx(1.0, abs=1e-4)

    deriv_cols_cam = telemetry_brtc.read_brtc_columns(str(tel_dir / f'{stem_68}.derived.brtc'))
    assert np.isnan(deriv_cols_cam['Cam Quat W'][1]) and deriv_cols_cam['Cam Quat W'][2] == pytest.approx(1.0, abs=1e-4)

    mock_s68 = _FakeSession(
        session_id='12_30_practice', session_name='12:30 Practice', short_name='Practice',
        date='2026-11-15', track_name='Buckmore Park', league='rfactor2', class_name=['rotax_senior_max'],
        meeting_dir=str(meeting_dir), meeting_folder='2026_11_15_buckmore_park',
        camera_projection={'vfov_deg': 50.0, 'resolution_px': [1920, 1080]},
    )
    mock_s61 = _FakeSession(
        session_id='13_00_qualifying', session_name='13:00 Qualifying', short_name='Qualifying',
        date='2026-11-15', track_name='Buckmore Park', league='rfactor2', class_name=['rotax_senior_max'],
        meeting_dir=str(meeting_dir), meeting_folder='2026_11_15_buckmore_park', camera_projection=None,
    )

    with (
        patch('location_handlers.auth.get_current_acl', return_value={'see_telemetry': True}),
        patch('location_handlers.auth.can_see_telemetry', return_value=True),
        patch('location_handlers.db.find_sessions', return_value=[mock_s68, mock_s61]),
        patch('location_handlers.db.load', return_value=pd.DataFrame()),
        patch('location_handlers.db.get_track', return_value={'sector_end': [], 'turns': []}),
        patch('location_handlers.plot_handlers.get_hero_names', return_value=[]),
    ):
        resp_api = client.get('/api/telemetry?league=rfactor2&class_name=rotax_senior_max&date=2026-11-15&track=Buckmore+Park')  # noqa: E501
        assert resp_api.status_code == 200
        by_sid = {item['session_id']: item for item in resp_api.get_json()}
        assert by_sid['12_30_practice']['camera_projection'] == {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}
        assert {c['name'] for c in cam_channels}.issubset(by_sid['12_30_practice']['columns'])
        assert 'Cam Quat W' in by_sid['12_30_practice']['columns']
        assert 'camera_projection' not in by_sid['13_00_qualifying']

        resp_csv = client.get(
            '/api/telemetry/export_csv?league=rfactor2&class_name=rotax_senior_max'
            '&date=2026-11-15&track=Buckmore+Park&session_id=12_30_practice'
        )
        assert resp_csv.status_code == 200
        csv_text = resp_csv.get_data(as_text=True)
        assert 'camera_vfov_deg,50.0' in csv_text and 'camera_resolution_px,1920x1080' in csv_text
        csv_lines = [line for line in csv_text.splitlines() if line.strip()]
        header_cols = csv_lines[-5].split(',')
        idx_cpx, idx_cqw, idx_gcqw = (
            header_cols.index('Local Cam Pos X'), header_cols.index('Local Cam Quat W'), header_cols.index('Cam Quat W')
        )
        r1, r2 = csv_lines[-3].split(','), csv_lines[-2].split(',')
        assert r1[idx_cpx] == '' and r1[idx_cqw] == '' and r1[idx_gcqw] == ''
        assert r2[idx_cpx] == '1.234' and r2[idx_cqw] == '1.000000' and r2[idx_gcqw] == '1.000000'

    with _patch_mcp_env(mock_keys, [mock_s68], ['Driver A'], {'lap_length': 1200.0, 'sector_end': [], 'turns': []}):
        listed = json.loads(mcp_server.list_sessions(track='Buckmore Park', date='2026-11-15'))
        assert len(listed) == 1 and listed[0]['camera_projection'] == {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}

        mcp_payload, cam_npz = _call_mcp_telemetry_npz(client, 'rf_key', {
            'session_id': '12_30_practice', 'track': 'Buckmore Park', 'date': '2026-11-15',
            'channels': ['Local Cam Pos X', 'Local Cam Quat X', 'Local Cam Quat W', 'Cam Quat W'],
        }, req_id=101)
        assert mcp_payload['camera_projection'] == {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}
        assert np.isnan(cam_npz['Local Cam Pos X'][1]) and np.isnan(cam_npz['Cam Quat W'][1])
        assert float(cam_npz['Local Cam Pos X'][2]) == pytest.approx(1.234, abs=1e-3)
        assert float(cam_npz['Local Cam Quat W'][2]) == pytest.approx(1.0, abs=1e-4)
        assert float(cam_npz['Cam Quat W'][2]) == pytest.approx(1.0, abs=1e-4)


def test_tobii_gaze_and_face_streams_retention_rollover_and_alignment(tmp_path: Path) -> None:
    """Verify tobii_gaze (16 ch) and tobii_face (13 ch) rollover append, zero retention, scale, and NaN/gap rules."""
    client = flask_app.app.test_client()
    mock_keys = {
        'tobii_key': {
            'upload_sessions': {'leagues': ['rfactor2'], 'drivers': ['Driver A']},
            'see_leagues': ['*'], 'see_telemetry': True,
        }
    }
    prim_meta = {
        'Track name': 'Buckmore Park', 'Date': '2026-11-15', 'Time': '15:00:00',
        'Driver name': 'Driver A', 'League': 'rfactor2', 'Class': '25_ksp_senior_max',
        'Session': 'Practice', 'Session ID': 'tobii_sess_1',
    }
    gaze_meta, face_meta = dict(prim_meta, stream='tobii_gaze'), dict(prim_meta, stream='tobii_face')
    prim_rows = [
        [round(i * 0.01, 3), 51.3100 + i * 1e-5, 0.5000 + i * 1e-5, 30.0 + i * 0.1, 1.0, float(i * 0.5)]
        for i in range(50)
    ]

    gaze_channels = [
        {'name': 'Time', 'scale': 0.0001},
        {'name': 'Gaze X', 'scale': 0.0001}, {'name': 'Gaze Y', 'scale': 0.0001},
        {'name': 'Gaze Unfiltered X', 'scale': 0.0001}, {'name': 'Gaze Unfiltered Y', 'scale': 0.0001},
        {'name': 'Left Gaze X', 'scale': 0.0001}, {'name': 'Left Gaze Y', 'scale': 0.0001},
        {'name': 'Right Gaze X', 'scale': 0.0001}, {'name': 'Right Gaze Y', 'scale': 0.0001},
        {'name': 'Left Pupil', 'scale': 0.001}, {'name': 'Right Pupil', 'scale': 0.001},
        {'name': 'Left Eye X', 'scale': 0.1}, {'name': 'Left Eye Y', 'scale': 0.1},
        {'name': 'Left Eye Z', 'scale': 0.1},
        {'name': 'Right Eye X', 'scale': 0.1}, {'name': 'Right Eye Y', 'scale': 0.1},
        {'name': 'Right Eye Z', 'scale': 0.1},
    ]

    def _gaze_row(t_s: float, gx: float, gy: float) -> list[float]:
        if math.isnan(gx):
            return [t_s] + [math.nan] * 16
        return [t_s, gx, gy, gx + 0.01, gy + 0.01, gx, gy, gx, gy, 3.25, 3.30, -32.0, 10.0, 620.0, 32.0, 10.0, 620.0]

    gaze_seg1 = [
        _gaze_row(0.000, 0.2000, 0.4000), _gaze_row(0.010, 0.0000, 0.0000),
        _gaze_row(0.020, -0.1500, 1.1200), _gaze_row(0.030, math.nan, math.nan),
        _gaze_row(0.050, 0.5000, 0.5000),
    ]
    gaze_seg2 = [_gaze_row(0.350, 0.7000, 0.8000), _gaze_row(0.370, 0.7200, 0.8200), _gaze_row(0.390, 0.7400, 0.8400)]

    face_channels = [
        {'name': 'Time', 'scale': 0.0001},
        {'name': 'Head Pos X', 'scale': 0.01}, {'name': 'Head Pos Y', 'scale': 0.01},
        {'name': 'Head Pos Z', 'scale': 0.01},
        {'name': 'Head Yaw', 'scale': 0.01}, {'name': 'Head Pitch', 'scale': 0.01},
        {'name': 'Head Roll', 'scale': 0.01},
        {'name': 'Eye Blink Left', 'scale': 0.0001}, {'name': 'Eye Blink Right', 'scale': 0.0001},
        {'name': 'Eye Squint Left', 'scale': 0.0001}, {'name': 'Eye Squint Right', 'scale': 0.0001},
        {'name': 'Eye Wide Left', 'scale': 0.0001}, {'name': 'Eye Wide Right', 'scale': 0.0001},
        {'name': 'Jaw Open', 'scale': 0.0001},
    ]

    def _face_row(t_s: float, yaw: float | None, blink: float = 0.0) -> list[float]:
        if yaw is None:
            return [t_s] + [math.nan] * 13
        return [t_s, 1.0, -2.0, -60.0, yaw, 3.0, -1.5, blink, blink, 0.05, 0.05, 0.10, 0.10, 0.0]

    face_seg1 = [
        _face_row(0.000, 0.0, 0.05), _face_row(0.030, 6.0, 0.15),
        _face_row(0.060, None), _face_row(0.090, None), _face_row(0.120, 12.0, 0.25),
    ]
    face_seg2 = [_face_row(0.420, -5.0, 0.30), _face_row(0.450, -8.0, 0.40), _face_row(0.480, -11.0, 0.50)]

    with _patch_upload_env(tmp_path, mock_keys, populate_ret='tobii_sess_1'):
        assert _post_stream(
            client, _pack_brt1_stream(prim_meta, _std_primary_channels(), prim_rows, compress=True),
            'tobii_key', compressed=True,
        ).status_code == 200
        for s_meta, s_ch, s_rows in (
            (gaze_meta, gaze_channels, gaze_seg1), (gaze_meta, gaze_channels, gaze_seg2),
            (face_meta, face_channels, face_seg1), (face_meta, face_channels, face_seg2),
        ):
            assert _post_stream(
                client, _pack_brt1_stream(s_meta, s_ch, s_rows, compress=True), 'tobii_key', compressed=True
            ).status_code == 200

    meeting_dir = tmp_path / 'rfactor2' / 'rotax_senior_max' / '2026_11_15_buckmore_park'
    tel_dir = meeting_dir / 'telemetry'
    stem = 'tobii_sess_1_driver_a'

    with patch('telemetry_store.db.get_track', return_value={}):
        assert telemetry_store.compact_driver_session(str(tel_dir), stem) is True

        gaze_aux, face_aux, deriv_p = (
            tel_dir / f'{stem}.aux.tobii_gaze.brtc', tel_dir / f'{stem}.aux.tobii_face.brtc',
            tel_dir / f'{stem}.derived.brtc',
        )
        gaze_man = telemetry_brtc.read_brtc_manifest(str(gaze_aux))
        face_man = telemetry_brtc.read_brtc_manifest(str(face_aux))
        assert gaze_man['row_count'] == len(gaze_seg1) + len(gaze_seg2)
        assert face_man['row_count'] == len(face_seg1) + len(face_seg2)
        assert face_man['columns']['Jaw Open']['has_data'] is True

        gaze_raw = telemetry_brtc.read_brtc_columns(str(gaze_aux), manifest=gaze_man)
        assert gaze_raw['Gaze X'][1] == pytest.approx(0.0, abs=1e-4)
        assert gaze_raw['Gaze X'][2] == pytest.approx(-0.15, abs=1e-4)
        assert gaze_raw['Gaze Y'][2] == pytest.approx(1.12, abs=1e-4) and np.isnan(gaze_raw['Gaze X'][3])

        deriv_man = telemetry_brtc.read_brtc_manifest(str(deriv_p))
        assert deriv_man['calculators']['aux_stream_align']['version'] == 3
        assert deriv_man['columns']['Gaze X']['preferred_scale'] == pytest.approx(0.0001)
        assert deriv_man['columns']['Jaw Open']['has_data'] is True

        active_cols, _ = telemetry_store.read_session_header(str(tel_dir), stem)
        assert {c['name'] for c in gaze_channels[1:] + face_channels[1:]}.issubset(active_cols)

        deriv_cols = telemetry_brtc.read_brtc_columns(str(deriv_p), manifest=deriv_man)
        assert deriv_cols['Gaze X'][2] == pytest.approx(-0.15, abs=1e-4)
        assert np.isnan(deriv_cols['Gaze X'][3]) and np.isnan(deriv_cols['Gaze X'][4])
        assert np.isnan(deriv_cols['Gaze X'][20]) and deriv_cols['Gaze X'][36] == pytest.approx(0.71, abs=1e-3)
        assert deriv_cols['Head Yaw'][1] == pytest.approx(2.0, abs=0.05)
        assert np.isnan(deriv_cols['Head Yaw'][7]) and np.isnan(deriv_cols['Head Yaw'][25])
        assert deriv_cols['Jaw Open'][1] == pytest.approx(0.0, abs=1e-4)

    mock_session = _FakeSession(
        session_id='tobii_sess_1', date='2026-11-15', track_name='Buckmore Park',
        league='rfactor2', class_name=['rotax_senior_max'],
        meeting_dir=str(meeting_dir), meeting_folder='2026_11_15_buckmore_park',
    )
    with _patch_mcp_env(mock_keys, [mock_session], ['Driver A'], {'lap_length': 1200.0, 'sector_end': [], 'turns': []}):  # noqa: E501
        for stream_name, req_cols in (
            ('tobii_gaze', ['Gaze X', 'Gaze Y', 'Left Pupil', 'Left Eye Z']),
            ('tobii_face', ['Head Yaw', 'Eye Blink Left', 'Jaw Open']),
        ):
            raw_payload, raw_npz = _call_mcp_telemetry_npz(client, 'tobii_key', {
                'session_id': 'tobii_sess_1', 'track': 'Buckmore Park', 'date': '2026-11-15',
                'channels': req_cols, 'raw_aux_stream': stream_name,
            }, req_id=102)
            assert raw_payload['raw_aux_stream'] == stream_name
            for rc in req_cols:
                assert rc in raw_payload['columns'] and rc in raw_npz.files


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

    ori_quats = [_ned_yaw_quat(h) for h in (0.0, 90.0, 180.0, 270.0, 0.0, 0.0)]
    cam_quats = ori_quats[:5] + [(math.nan, math.nan, math.nan, math.nan)]
    gaze_u_vals = [0.5, 0.85, 0.15, 0.5, math.nan, 0.5]
    gaze_v_vals = [0.5, 0.5, 0.1, 0.9, math.nan, 0.5]

    xs = [float(i) for i in range(len(ori_quats))]
    zs = [float(i) * 2.0 for i in range(len(ori_quats))]
    lats, lons = zip(*(origin.to_gps(x, z) for x, z in zip(xs, zs)))

    primary_cols = {
        'Time': np.array([i * 0.01 for i in range(len(ori_quats))], dtype=np.float64),
        'Latitude': np.array(lats, dtype=np.float64), 'Longitude': np.array(lons, dtype=np.float64),
        'Speed': np.full(len(ori_quats), 40.0, dtype=np.float64),
        'Lap': np.ones(len(ori_quats), dtype=np.float64),
        'Lap Distance': np.array([float(i) * 2.0 for i in range(len(ori_quats))], dtype=np.float64),
        'x': np.array(xs, dtype=np.float64), 'z': np.array(zs, dtype=np.float64),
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
    prim_scales = {k: telemetry_store.default_brt1_scale_for_channel(k) for k in primary_cols}
    prim_meta = {
        'track_name': 'Buckmore Park', 'league': 'kartsim', 'driver_name': 'Driver A',
        'session_start_date': '2026-11-15', 'camera_projection': {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]},
    }
    stem = '15_30_practice_driver_a'
    telemetry_brtc.write_brtc(
        str(tel_dir / f'{stem}.primary.brtc'), columns=primary_cols, preferred_scales=prim_scales,
        metadata=prim_meta, column_order=list(primary_cols.keys()),
    )
    aux_path = tel_dir / f'{stem}.aux.tobii_gaze.brtc'
    telemetry_brtc.write_brtc(
        str(aux_path),
        columns={
            'Time': np.array([i * 0.01 for i in range(len(ori_quats))], dtype=np.float64),
            'Gaze X': np.array(gaze_u_vals, dtype=np.float64), 'Gaze Y': np.array(gaze_v_vals, dtype=np.float64),
        },
        preferred_scales={'Time': 0.0001, 'Gaze X': 0.0001, 'Gaze Y': 0.0001},
        metadata={'stream': 'tobii_gaze', 'session_start_date': '2026-11-15'},
        column_order=['Time', 'Gaze X', 'Gaze Y'],
    )

    loaded_cols, _, loaded_meta = telemetry_store.read_driver_columns(
        str(tel_dir), stem, track_data={'track_name': 'Buckmore Park', 'lap_length': 1200.0},
    )
    assert loaded_meta is not None
    assert {
        'Ori Quat X', 'Ori Quat Y', 'Ori Quat Z', 'Ori Quat W',
        'Cam Quat X', 'Cam Quat Y', 'Cam Quat Z', 'Cam Quat W',
        'Kart Heading', 'Gaze Heading', 'Gaze Yaw Offset', 'Gaze Pitch',
    }.issubset(loaded_cols)
    assert {'Gaze Target Lat', 'Gaze Target Lon', 'Gaze Lookahead'}.isdisjoint(loaded_cols)

    for idx in range(4):
        exp_kart = rfactor.reconstruct_kart_heading(ori_quats[idx], origin)
        exp_gaze = rfactor.reconstruct_gaze_map_yaw(gaze_u_vals[idx], gaze_v_vals[idx], cam_quats[idx], proj, origin)
        exp_yaw_off = (exp_gaze - exp_kart + 180.0) % 360.0 - 180.0
        exp_pitch = rfactor.reconstruct_gaze_pitch_deg(gaze_u_vals[idx], gaze_v_vals[idx], cam_quats[idx], proj)
        assert loaded_cols['Kart Heading'][idx] == pytest.approx(exp_kart, abs=0.05)
        assert loaded_cols['Gaze Heading'][idx] == pytest.approx(exp_gaze, abs=0.05)
        assert loaded_cols['Gaze Yaw Offset'][idx] == pytest.approx(exp_yaw_off, abs=0.05)
        assert loaded_cols['Gaze Pitch'][idx] == pytest.approx(exp_pitch, abs=0.05)

    for k, exp_deg in enumerate((2.0, 92.0, 182.0, 272.0)):
        assert float(loaded_cols['Kart Heading'][k]) == pytest.approx(exp_deg, abs=0.02)

    geo_turn_quats = [telemetry_calculators.rt_track_data.local_ned_quat_to_geodetic_ned(q, origin) for q in ori_quats[:4]]  # noqa: E501
    center_turn_out = telemetry_calculators.reconstruct_gaze_arrays(
        qx=np.array([q[0] for q in geo_turn_quats], dtype=np.float64),
        qy=np.array([q[1] for q in geo_turn_quats], dtype=np.float64),
        qz=np.array([q[2] for q in geo_turn_quats], dtype=np.float64),
        qw=np.array([q[3] for q in geo_turn_quats], dtype=np.float64),
        gaze_u=np.full(4, 0.5, dtype=np.float64), gaze_v=np.full(4, 0.5, dtype=np.float64),
        camera_projection={'vfov_deg': 50.0, 'resolution_px': [1920, 1080]},
    )
    for k, exp_deg in enumerate((2.0, 92.0, 182.0, 272.0)):
        assert float(center_turn_out['Gaze Heading'][k]) == pytest.approx(exp_deg, abs=0.01)

    assert loaded_cols['Gaze Yaw Offset'][0] == pytest.approx(0.0, abs=0.05)
    assert loaded_cols['Gaze Pitch'][0] == pytest.approx(0.0, abs=0.05)
    assert loaded_cols['Gaze Yaw Offset'][1] > 15.0 and loaded_cols['Gaze Yaw Offset'][2] < -15.0
    assert loaded_cols['Gaze Pitch'][2] > 10.0 and loaded_cols['Gaze Pitch'][3] < -10.0
    for gap_idx in (4, 5):
        for col in ('Gaze Heading', 'Gaze Yaw Offset', 'Gaze Pitch'):
            assert math.isnan(float(loaded_cols[col][gap_idx]))
    assert math.isnan(float(loaded_cols['Cam Quat W'][5]))

    # Provenance checks & staleness triggers (calculator version bump and TrackOrigin angle change)
    deriv_path = tel_dir / f'{stem}.derived.brtc'
    deriv_man = telemetry_brtc.read_brtc_manifest(str(deriv_path))
    assert deriv_man['calculators']['sim_local_quat_to_ned']['version'] == 1
    assert deriv_man['calculators']['sim_quat_kinematics']['version'] == 3
    assert deriv_man['calculators']['gaze_kinematics']['version'] == 4
    assert deriv_man['columns']['Gaze Heading']['preferred_scale'] == pytest.approx(0.01, abs=1e-6)

    stale_man = dict(deriv_man, calculators={
        **deriv_man['calculators'],
        'gaze_kinematics': {**deriv_man['calculators']['gaze_kinematics'], 'version': 3},
    })
    assert not telemetry_calculators.is_derived_manifest_fresh(
        stale_man, len(ori_quats), prim_meta, {'track_name': 'Buckmore Park', 'lap_length': 1200.0}, {'tobii_gaze': str(aux_path)}  # noqa: E501
    )

    shifted_origin = rfactor.RFactorTrackOrigin(
        lat=origin.lat, lon=origin.lon,
        correction=telemetry_calculators.rt_track_data.Correction(
            north_m=origin.correction.north_m, east_m=origin.correction.east_m, angle_deg=origin.correction.angle_deg + 5.0,  # noqa: E501
        ),
        heading=origin.heading,
    )
    with patch('telemetry_calculators.resolve_simulator_origin', return_value=shifted_origin):
        assert not telemetry_calculators.is_derived_manifest_fresh(
            deriv_man, len(ori_quats), prim_meta, {'track_name': 'Buckmore Park', 'lap_length': 1200.0}, {'tobii_gaze': str(aux_path)}  # noqa: E501
        )

    mock_sess = _FakeSession(
        session_id='15_30_practice', date='2026-11-15', track_name='Buckmore Park',
        league='kartsim', class_name=['25_ksp_senior_max'],
        meeting_dir=str(meeting_dir), meeting_folder='2026_11_15_buckmore_park',
        camera_projection={'vfov_deg': 50.0, 'resolution_px': [1920, 1080]},
    )
    mock_keys = {'gaze_key': {'see_leagues': ['*'], 'see_telemetry': True}}
    client = flask_app.app.test_client()
    with _patch_mcp_env(mock_keys, [mock_sess], ['Driver A'], {'track_name': 'Buckmore Park', 'lap_length': 1200.0}):
        _, gaze_npz = _call_mcp_telemetry_npz(client, 'gaze_key', {
            'session_id': '15_30_practice', 'track': 'Buckmore Park', 'date': '2026-11-15',
            'channels': ['Gaze Heading', 'Gaze Yaw Offset', 'Gaze Pitch', 'Kart Heading'],
        }, req_id=103)
        assert float(gaze_npz['Kart Heading'][0]) == pytest.approx(2.0, abs=0.05)
        assert float(gaze_npz['Gaze Yaw Offset'][0]) == pytest.approx(0.0, abs=0.05)
        assert float(gaze_npz['Gaze Pitch'][2]) > 10.0
        assert np.isnan(gaze_npz['Gaze Yaw Offset'][4]) and np.isnan(gaze_npz['Gaze Pitch'][5])


def test_gaze_kinematics_unknown_track_affine_and_pitch_symmetry() -> None:
    """Verify least-squares affine local->NED alignment on unlisted tracks and symmetric yaw/pitch."""
    n = 20
    xs = np.linspace(0.0, 60.0, n) + 5.0 * np.sin(np.linspace(0.0, 2.0 * math.pi, n))
    zs = np.linspace(0.0, 80.0, n) + 7.0 * np.cos(np.linspace(0.0, 2.0 * math.pi, n))
    origin_ref = rfactor.RFactorTrackOrigin(lat=34.87, lon=-118.26, heading=25.0)
    lats, lons = zip(*(origin_ref.to_gps(float(x), float(z)) for x, z in zip(xs, zs)))
    prim_cols = {
        'Time': np.linspace(0.0, 0.2, n, dtype=np.float64),
        'Latitude': np.array(lats, dtype=np.float64), 'Longitude': np.array(lons, dtype=np.float64),
        'x': xs, 'z': zs, 'Speed': np.full(n, 30.0, dtype=np.float64),
        'Local Ori Quat X': np.zeros(n, dtype=np.float64), 'Local Ori Quat Y': np.zeros(n, dtype=np.float64),
        'Local Ori Quat Z': np.zeros(n, dtype=np.float64), 'Local Ori Quat W': np.ones(n, dtype=np.float64),
        'Local Cam Quat X': np.zeros(n, dtype=np.float64), 'Local Cam Quat Y': np.zeros(n, dtype=np.float64),
        'Local Cam Quat Z': np.zeros(n, dtype=np.float64), 'Local Cam Quat W': np.ones(n, dtype=np.float64),
        'Gaze X': np.concatenate([np.array([0.5, 0.85, 0.15]), np.full(n - 3, 0.5)]),
        'Gaze Y': np.concatenate([np.array([0.5, 0.1, 0.9]), np.full(n - 3, 0.5)]),
    }
    meta_unlisted = {
        'league': 'kartsim', 'track_name': 'Synthetic Unlisted Test Circuit',
        'camera_projection': {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]},
    }
    d_cols, _, _, _ = telemetry_calculators.compute_derived_columns_and_laps(
        primary_cols=prim_cols, metadata=meta_unlisted,
        track_info={'track_name': 'Synthetic Unlisted Test Circuit', 'lap_length': 1000.0},
    )
    assert float(d_cols['Kart Heading'][0]) == pytest.approx(25.0, abs=0.02)
    assert float(d_cols['Gaze Heading'][0]) == pytest.approx(25.0, abs=0.02)
    assert float(d_cols['Gaze Yaw Offset'][0]) == pytest.approx(0.0, abs=0.01)
    assert float(d_cols['Gaze Yaw Offset'][1]) > 15.0
    assert float(d_cols['Gaze Yaw Offset'][2]) == pytest.approx(-float(d_cols['Gaze Yaw Offset'][1]), abs=0.01)
    assert float(d_cols['Gaze Pitch'][1]) > 10.0
    assert float(d_cols['Gaze Pitch'][2]) == pytest.approx(-float(d_cols['Gaze Pitch'][1]), abs=0.01)

    half_south = 0.5 * math.radians(179.0)
    rx, ry, rz, rw = telemetry_calculators.rotate_ned_quats_by_yaw_deg(
        np.zeros(2, dtype=np.float64), np.zeros(2, dtype=np.float64),
        np.array([math.sin(half_south), math.sin(half_south + 0.05)], dtype=np.float64),
        np.array([math.cos(half_south), math.cos(half_south + 0.05)], dtype=np.float64),
        5.0,
    )
    assert float(rx[0] * rx[1] + ry[0] * ry[1] + rz[0] * rz[1] + rw[0] * rw[1]) > 0.99


def test_sim_quat_kinematics_slip_angles_ned_frd() -> None:
    """Slip Angle Front/Rear must be centered around 0 deg (not +-180 deg) for NED+FRD quats."""
    n = 5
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
    toe = np.array([0.0, 0.0, 0.0, 0.0, math.radians(10.0)], dtype=np.float64)
    prim_cols = {
        'Time': np.linspace(0.0, 0.4, n, dtype=np.float64),
        'Latitude': lats, 'Longitude': lons, 'Speed': np.full(n, 20.0, dtype=np.float64),
        'Ori Quat X': np.zeros(n, dtype=np.float64), 'Ori Quat Y': np.zeros(n, dtype=np.float64),
        'Ori Quat Z': np.array([math.sin(0.5 * math.radians(h)) for h in headings_deg], dtype=np.float64),
        'Ori Quat W': np.array([math.cos(0.5 * math.radians(h)) for h in headings_deg], dtype=np.float64),
        'Toe FL': toe, 'Toe FR': toe,
    }
    d_cols, _, _, _ = telemetry_calculators.compute_derived_columns_and_laps(
        primary_cols=prim_cols, metadata={'league': 'kartsim', 'track_name': 'Rowrah'},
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

    class _CustomOrigin(rt_track_data.TrackOrigin):
        def to_gps(self, x: float, z: float) -> tuple[float, float]:
            return self.lat + z * 1e-5, self.lon + x * 1e-5

    origins: list[rt_track_data.TrackOrigin] = [
        rfactor.RFactorTrackOrigin(
            lat=53.0384039, lon=-0.6612883,
            correction=rt_track_data.Correction(north_m=-5.0, east_m=27.0, angle_deg=-0.5), heading=17.5,
        ),
        rfactor.RFactorTrackOrigin(lat=51.0, lon=0.0),
        assetto_corsa.AssettoCorsaTrackOrigin(
            lat=45.61389, lon=9.28624,
            correction=rt_track_data.Correction(north_m=819.5, east_m=-33.0, angle_deg=-0.21), heading=-12.25,
        ),
        _CustomOrigin(lat=50.0, lon=-1.0),
    ]

    for origin in origins:
        lat_vec, lon_vec = telemetry_calculators.compute_gps_from_local_xz(x_arr, z_arr, origin)
        for i, (xv, zv) in enumerate(zip(x_arr, z_arr)):
            if math.isfinite(xv) and math.isfinite(zv):
                exp_lat, exp_lon = origin.to_gps(float(xv), float(zv))
                assert lat_vec[i] == pytest.approx(exp_lat, abs=1e-12)
                assert lon_vec[i] == pytest.approx(exp_lon, abs=1e-12)
            else:
                assert np.isnan(lat_vec[i]) and np.isnan(lon_vec[i])


def test_read_brt1_segment_header_encoder_and_selective_decode(tmp_path: Path) -> None:
    """Verify header-only read, BRT1SegmentEncoder round-trip, NaN stickiness, recovery, and channel subset."""
    seg_path = tmp_path / 'sample.brt1'
    meta = {
        'Track name': 'PFI', 'Date': '2026-11-20', 'Time': '18:30:36',
        'Driver name': 'Driver A', 'League': 'kartsim', 'Class': 'cadet', 'Session': 'Practice',
    }
    channels = [
        {'name': 'Time', 'scale': 0.001}, {'name': 'x', 'scale': 0.01}, {'name': 'z', 'scale': 0.01},
        {'name': 'Speed', 'scale': 0.01}, {'name': 'Avg Track Wetness', 'scale': 0.001}, {'name': 'Lap', 'scale': 1.0},
    ]

    raw = bytearray()
    raw.extend(telemetry_store.pack_brt1_chunk(0x01, b'BRT1'))
    raw.extend(telemetry_store.pack_brt1_chunk(0x02, json.dumps({'metadata': meta, 'channels': channels}).encode('utf-8')))  # noqa: E501
    raw.extend(telemetry_store.pack_brt1_chunk(0x03, struct.pack('<6d', 0.0, 10.0, 20.0, 15.0, 0.05, 1.0)))
    raw.extend(telemetry_store.pack_brt1_chunk(0x04, struct.pack('<6h', 10, 50, -30, 25, 0, 0)))
    row2 = struct.pack('<6h', 10, 50, -30, -32768, -32768, 0)
    row3 = struct.pack('<6h', 10, 50, -30, 100, 5, 0)  # NaN must stay sticky at row3 until 0x03 keyframe!
    raw.extend(telemetry_store.pack_brt1_chunk(0x04, row2 + row3))
    raw.extend(telemetry_store.pack_brt1_chunk(0x03, struct.pack('<6d', 0.04, 12.0, 18.8, 16.0, 0.08, 2.0)))
    raw.extend(telemetry_store.pack_brt1_chunk(0x04, struct.pack('<6h', 10, 10, 10, 10, 2, 0)))
    raw.extend(b'\x20\x00\x04\x01\x02\x03')  # Trailing truncated chunk without EOS
    seg_path.write_bytes(bytes(raw))

    h_meta, h_names, h_scales, h_dt = telemetry_store.read_brt1_segment_header(str(seg_path))
    assert h_meta['Driver name'] == 'Driver A'
    assert h_names == ['Time', 'x', 'z', 'Speed', 'Avg Track Wetness', 'Lap']
    assert h_scales['x'] == pytest.approx(0.01)
    assert (h_dt.hour, h_dt.minute, h_dt.second) == (18, 30, 36)

    _, full_names, _, full_cols, _ = telemetry_store.read_brt1_segment(str(seg_path))
    assert full_names == h_names and len(full_cols['Time']) == 6
    assert np.allclose(full_cols['Time'], [0.0, 0.01, 0.02, 0.03, 0.04, 0.05], atol=1e-6)
    assert np.allclose(full_cols['x'], [10.0, 10.5, 11.0, 11.5, 12.0, 12.1], atol=1e-6)
    assert full_cols['Speed'][0] == pytest.approx(15.0) and full_cols['Speed'][1] == pytest.approx(15.25)
    assert np.isnan(full_cols['Speed'][2]) and np.isnan(full_cols['Speed'][3])
    assert full_cols['Speed'][4] == pytest.approx(16.0) and full_cols['Speed'][5] == pytest.approx(16.1)
    assert np.isnan(full_cols['Avg Track Wetness'][2]) and np.isnan(full_cols['Avg Track Wetness'][3])
    assert full_cols['Avg Track Wetness'][5] == pytest.approx(0.082)

    _, sel_names, sel_scales, sel_cols, _ = telemetry_store.read_brt1_segment(
        str(seg_path), requested_channels={'x', 'z'}
    )
    assert sel_names == ['Time', 'x', 'z'] and set(sel_scales.keys()) == {'Time', 'x', 'z'}
    np.testing.assert_allclose(sel_cols['x'], full_cols['x'], atol=1e-12)
    np.testing.assert_allclose(sel_cols['z'], full_cols['z'], atol=1e-12)

    # BRT1SegmentEncoder round-trip including NaN -> baseline keyframe recovery
    enc_path = tmp_path / 'encoded.brt1'
    enc = telemetry_store.BRT1SegmentEncoder(str(enc_path), meta, ['Time', 'Speed'], [0.001, 0.01])
    for r in ([0.0, 10.0], [0.01, 10.5], [0.02, math.nan], [0.03, 12.0]):
        enc.append_row(r)
    enc.close()
    _, _, _, enc_cols, _ = telemetry_store.read_brt1_segment(str(enc_path))
    assert np.isnan(enc_cols['Speed'][2]) and enc_cols['Speed'][3] == pytest.approx(12.0, abs=1e-4)

    # Corrupt magic / missing 0x02 metadata errors
    bad_hdr = tmp_path / 'bad_hdr.brt1'
    bad_hdr.write_bytes(b'\x04\x00\x01NOPE')
    with pytest.raises(ValueError, match='Invalid BRT1 header'):
        telemetry_store.read_brt1_segment_header(str(bad_hdr))
    with pytest.raises(ValueError, match='Invalid BRT1 header'):
        telemetry_store.read_brt1_segment(str(bad_hdr))

    uncreated_seg = tmp_path / 'should_not_exist.brt1'
    for bad_scales, err_msg in (
        ([0.001], 'channel_scales length'),
        ([0.001, 0.0], 'finite and > 0'),
        ([0.001, -0.5], 'finite and > 0'),
        ([0.001, math.nan], 'finite and > 0'),
    ):
        with pytest.raises(ValueError, match=err_msg):
            telemetry_store.BRT1SegmentEncoder(str(uncreated_seg), meta, ['Time', 'Speed'], bad_scales)
    assert not uncreated_seg.exists()
    with pytest.raises(ValueError, match='Row length'):
        enc.append_row([0.04])


def test_track_lap_indexing_v2_provenance_and_staleness() -> None:
    """Verify track_lap_indexing is bumped to v2 and marks v1 manifests stale."""
    n = 12
    track_info: dict[str, Any] = {
        'track_name': 'Synthetic Track', 'lap_length': 100.0,
        'center_line': [
            {'lat': 53.0, 'lon': -0.66, 'dist': 0.0},
            {'lat': 53.0, 'lon': -0.659, 'dist': 60.0},
            {'lat': 53.0004, 'lon': -0.6595, 'dist': 80.0},
        ],
    }
    prim_cols = {
        'Time': np.linspace(0.0, 1.1, n, dtype=np.float64),
        'Latitude': np.full(n, 53.0, dtype=np.float64),
        'Longitude': np.linspace(-0.66, -0.659, n, dtype=np.float64),
    }
    meta: dict[str, Any] = {'league': 'kartsim', 'track_name': 'Synthetic Track'}

    d_cols, _, _, provenance = telemetry_calculators.compute_derived_columns_and_laps(
        primary_cols=prim_cols, metadata=meta, track_info=track_info,
    )
    assert provenance['track_lap_indexing']['version'] == 2
    assert 'Lap' in d_cols and 'Lap Distance' in d_cols

    derived_man = {'row_count': n, 'calculators': provenance}
    assert telemetry_calculators.is_derived_manifest_fresh(derived_man, n, meta, track_info, {})
    stale_man = {
        'row_count': n,
        'calculators': {**provenance, 'track_lap_indexing': {**provenance['track_lap_indexing'], 'version': 1}},
    }
    assert not telemetry_calculators.is_derived_manifest_fresh(stale_man, n, meta, track_info, {})


def test_telemetry_store_pure_helpers_and_gps_filtering(tmp_path: Path) -> None:
    """Unit-test stream name validation, suffix stripping, stem discovery, column merging, and GPS filtering."""
    assert telemetry_store.normalize_stream_name(None) == ''
    assert telemetry_store.normalize_stream_name('  SpikerBit ') == 'spikerbit'
    for bad in ('primary', 'PRIMARY', 'bad/name', 'has space'):
        with pytest.raises(ValueError, match='Invalid stream name'):
            telemetry_store.normalize_stream_name(bad)

    for fn in (
        '14_30_driver.primary.brtc', '14_30_driver.derived.brtc',
        '14_30_driver.aux.spikerbit.brtc', '14_30_driver.active', '14_30_driver.csv', '14_30_driver',
    ):
        assert telemetry_store.strip_telemetry_suffix(fn) == '14_30_driver'

    assert telemetry_store.should_smooth_channel('GForceLat') is True
    assert telemetry_store.should_smooth_channel('Speed') is False

    # .active/ containing only aux_* without _primary is ignored by list_driver_stems
    tel_dir = tmp_path / 'telemetry'
    aux_only = tel_dir / '14_30_practice_driver.active' / 'aux_spikerbit'
    aux_only.mkdir(parents=True)
    (aux_only / 'seg.brt1').write_bytes(b'x')
    assert telemetry_store.list_driver_stems(str(tel_dir)) == []
    assert telemetry_store.has_telemetry_in_dir(str(tmp_path)) is False

    prim_seg = tel_dir / '14_30_practice_driver.active' / '_primary'
    prim_seg.mkdir(parents=True)
    (prim_seg / 'seg.brt1').write_bytes(b'x')
    assert telemetry_store.list_driver_stems(str(tel_dir)) == ['14_30_practice_driver']
    assert telemetry_store.has_telemetry_in_dir(str(tmp_path), '14_30_practice') is True
    assert telemetry_store.has_telemetry_in_dir(str(tmp_path), '14_3') is False

    # _append_or_prune_columns pads missing channels with NaN and prunes overwritten timestamps
    merged_cols, merged_order = telemetry_store._append_or_prune_columns(
        {'Time': np.array([0.0, 1.0, 2.0]), 'Speed': np.array([10.0, 20.0, 99.0])},
        ['Time', 'Speed'],
        {'Time': np.array([1.5, 3.0]), 'Throttle': np.array([50.0, 80.0])},
        ['Time', 'Throttle'],
    )
    assert merged_order == ['Time', 'Speed', 'Throttle']
    assert np.allclose(merged_cols['Time'], [0.0, 1.0, 1.5, 3.0])
    assert np.isnan(merged_cols['Speed'][2]) and merged_cols['Speed'][1] == 20.0
    assert np.isnan(merged_cols['Throttle'][0]) and merged_cols['Throttle'][3] == 80.0

    # _filter_primary_rows_by_gps_and_time drops NaN times, (0, 0) coords, and >5 km GPS spikes
    filtered = telemetry_store._filter_primary_rows_by_gps_and_time(
        {
            'Time': np.array([0.0, np.nan, 2.0, 3.0]),
            'Latitude': np.array([51.0, 51.0, 0.0, 60.0]),
            'Longitude': np.array([0.5, 0.5, 0.0, 0.5]),
        },
        {},
        {'origin': {'lat': 51.0, 'lon': 0.5}},
    )
    assert list(filtered['Time']) == [0.0]

    # ISO-8601 timestamp parsing with Z / positive / negative numeric offsets and day rollover
    base_mid = dt.datetime(2026, 5, 10, 0, 0, 0)
    assert telemetry_store._parse_iso_timestamp_to_midnight_sec('2026-05-10T01:02:03.5Z', base_mid) == (
        pytest.approx(3723.5), dt.date(2026, 5, 10),
    )
    assert telemetry_store._parse_iso_timestamp_to_midnight_sec('2026-05-10T01:02:03+02:00', base_mid) == (
        pytest.approx(3723.0), dt.date(2026, 5, 10),
    )
    assert telemetry_store._parse_iso_timestamp_to_midnight_sec('2026-05-10T01:02:03-05:00', base_mid) == (
        pytest.approx(3723.0), dt.date(2026, 5, 10),
    )
    assert telemetry_store._parse_iso_timestamp_to_midnight_sec('2026-05-11T00:00:05-0500', base_mid) == (
        pytest.approx(86405.0), dt.date(2026, 5, 11),
    )

    # Stem & stream name path-traversal guards
    for bad_stem in ('', '.', '..', '../escape', 'a/b', 'a\\b', 'bad\x00stem'):
        with pytest.raises(ValueError, match='Invalid driver_stem'):
            telemetry_store.primary_brtc_path(str(tel_dir), bad_stem)
        with pytest.raises(ValueError, match='Invalid driver_stem'):
            telemetry_store.aux_brtc_path(str(tel_dir), bad_stem, 'spikerbit')
        with pytest.raises(ValueError, match='Invalid driver_stem'):
            telemetry_store.create_active_segment_path(str(tel_dir), bad_stem, '')
    with pytest.raises(ValueError, match='non-empty'):
        telemetry_store.aux_brtc_path(str(tel_dir), '14_30_driver', '')
    with pytest.raises(ValueError, match='Invalid stream name'):
        telemetry_store.aux_brtc_path(str(tel_dir), '14_30_driver', '../bad')

    # Ephemeral cache hit when compacted .aux.*.brtc coexists with active _primary segment
    cache_tel_dir = tmp_path / 'eph_cache_hit' / 'telemetry'
    cache_tel_dir.mkdir(parents=True)
    stem = '14_30_driver_a'
    aux_p = telemetry_store.aux_brtc_path(str(cache_tel_dir), stem, 'spikerbit')
    telemetry_brtc.write_brtc(
        aux_p,
        columns={'Time': np.array([10.0, 10.1, 10.2]), 'EEG': np.array([1.0, 2.0, 3.0])},
        metadata={'Driver name': 'Driver A'},
    )
    seg_p = telemetry_store.create_active_segment_path(str(cache_tel_dir), stem, '')
    seg_enc = telemetry_store.BRT1SegmentEncoder(seg_p, {'Driver name': 'Driver A'}, ['Time', 'Speed'], [0.001, 0.01])
    for r in ([10.0, 20.0], [10.1, 21.0], [10.2, 22.0]):
        seg_enc.append_row(r)
    seg_enc.close()

    with patch(
        'telemetry_store._write_derived_from_primary',
        wraps=telemetry_store._write_derived_from_primary,
    ) as spy_write:
        p1 = telemetry_store.ensure_readable_brtc(str(cache_tel_dir), stem, track_info={})
        p2 = telemetry_store.ensure_readable_brtc(str(cache_tel_dir), stem, track_info={})
        assert p1 is not None and p2 == p1
        assert spy_write.call_count == 1
    telemetry_store._clear_ephemeral_cache(str(cache_tel_dir), stem)


def test_telemetry_calculator_pure_helpers() -> None:
    """Unit-test format_lap_time_str, detect_is_outlap, build_laps_manifest, and compute_course_deg."""
    assert telemetry_calculators.format_lap_time_str(0.0) == 'Unknown'
    assert telemetry_calculators.format_lap_time_str(-1.0) == 'Unknown'
    assert telemetry_calculators.format_lap_time_str(45.123) == '45.123'
    assert telemetry_calculators.format_lap_time_str(65.007) == '1:05.007'

    assert telemetry_calculators.detect_is_outlap(np.array([25.0, 100.0]), np.array([0.0, 100.0])) is True
    assert telemetry_calculators.detect_is_outlap(np.array([0.0, 400.0]), np.array([0.0, 1000.0])) is True
    assert telemetry_calculators.detect_is_outlap(np.array([0.0, 990.0]), np.array([0.0, 1000.0])) is False

    assert telemetry_calculators.build_laps_manifest(np.array([]), np.array([]), np.array([])) == []
    # Raw lap 1 (outlap 50..100m, 5s), raw 2 (10s), raw 3 (11s), raw 4 (pit-wait 200s > 10x median)
    laps = telemetry_calculators.build_laps_manifest(
        np.array([1.0, 1.0, 2.0, 2.0, 3.0, 3.0, 4.0, 4.0]),
        np.array([50.0, 100.0, 0.0, 1000.0, 0.0, 1000.0, 0.0, 1000.0]),
        np.array([0.0, 4.0, 5.0, 14.0, 15.0, 25.0, 26.0, 226.0]),
    )
    assert [lp['lap_num'] for lp in laps] == [0, 1, 2, 3]
    assert [lp['is_outlap'] for lp in laps] == [True, False, False, False]
    assert [lp['is_valid'] for lp in laps] == [False, True, True, False]

    # Leading NaN backfill, North (~0 deg), stationary hold, East (~90 deg)
    course = telemetry_calculators.compute_course_deg(
        np.array([np.nan, 51.0, 51.001, 51.001, 51.001]),
        np.array([np.nan, 0.0, 0.0, 0.0, 0.001]),
    )
    assert course[0] == pytest.approx(0.0, abs=1e-6)
    assert course[2] == pytest.approx(0.0, abs=1e-6)
    assert course[3] == pytest.approx(0.0, abs=1e-6)
    assert course[4] == pytest.approx(90.0, abs=1e-3)
