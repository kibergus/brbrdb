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

import csv
import datetime
import gzip
import io
import json
import math
import os
import struct
import zlib
from pathlib import Path
from typing import Any
from unittest.mock import PropertyMock, patch

import brotli  # type: ignore[import-untyped]
import numpy as np
import pandas as pd
import pytest
from werkzeug.exceptions import BadRequest, NotFound

import _telemetry_native
import app
import session_time
import telemetry_brtc
import telemetry_store
import upload_handlers
from database import config, db
from race_tools import assetto_corsa, rfactor
from upload_handlers import (
    CSVSessionMetadata,
    StreamingByteReader,
    merge_driver_summary,
    parse_csv_metadata_rows,
    parse_json_metadata,
)

_REMOTE = {'REMOTE_ADDR': '192.168.1.100'}


@pytest.fixture(autouse=True)
def mock_upload_handlers_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upload_handlers, 'DATA_DIR', str(tmp_path))


def _auth_keys(
    drivers: list[str] | None = None,
    leagues: list[str] | None = None,
    see_telemetry: bool = True,
) -> dict[str, Any]:
    return {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'] if drivers is None else drivers,
                'leagues': ['*'] if leagues is None else leagues,
            },
            'see_telemetry': see_telemetry,
        }
    }


def _make_session_meta(**overrides: Any) -> CSVSessionMetadata:
    defaults: dict[str, Any] = {
        'driver_name': 'Driver A',
        'track_name': 'Rowrah',
        'league': 'kartsim',
        'class_name': 'cadet',
        'session_name': 'Practice',
        'session_start_datetime': datetime.datetime(2026, 5, 10, 14, 30),
    }
    defaults.update(overrides)
    return CSVSessionMetadata(**defaults)


def _make_csv(
    rows: list[str] | None = None,
    *,
    header: str = 'Time,Latitude,Longitude,Speed,Lap',
    extra_meta: dict[str, str] | None = None,
    omit_meta: set[str] | None = None,
    **meta_overrides: str,
) -> str:
    meta: dict[str, str] = {
        'Track name': 'Rowrah',
        'Date': '2026-05-10',
        'Time': '14:30:00',
        'Driver name': 'Driver A',
        'League': 'kartsim',
        'Class': 'cadet',
        'Session': 'Practice',
    }
    key_map = {
        'track_name': 'Track name',
        'date': 'Date',
        'time': 'Time',
        'driver_name': 'Driver name',
        'league': 'League',
        'class_name': 'Class',
        'session_name': 'Session',
    }
    for k, v in meta_overrides.items():
        meta[key_map.get(k, k)] = v
    if extra_meta:
        meta.update(extra_meta)
    for k in omit_meta or set():
        meta.pop(k, None)

    meta_lines = [f'{k},{v}' for k, v in meta.items()]
    body_rows = ['2026-05-10T14:30:00.000Z,54.123,-3.123,10.0,1'] if rows is None else rows
    parts = meta_lines + ['', header] + body_rows
    return '\n'.join(parts) + '\n'


def _make_files_payload(
    meta_overrides: dict[str, Any] | None = None,
    results_csv: str | None = None,
    penalties_csv: str | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        'league': 'kartsim',
        'class_name': 'cadet',
        'track_name': 'Rowrah',
        'session_name': 'Practice',
        'session_start_datetime': '2026-05-10 14:30',
    }
    if meta_overrides:
        metadata.update(meta_overrides)
    csv_body = results_csv or 'Pos,Positions Gained,No,Name,Laps,Time\n1,0,10,Driver A,5,5:00.000\n'
    payload: dict[str, Any] = {
        'metadata': (io.BytesIO(json.dumps(metadata).encode('utf-8')), 'metadata.json'),
        'results': (io.BytesIO(csv_body.encode('utf-8')), 'results.csv'),
    }
    if penalties_csv is not None:
        payload['penalties'] = (io.BytesIO(penalties_csv.encode('utf-8')), 'penalties.csv')
    return payload


def _make_brt1_stream(
    metadata: dict[str, Any],
    channels: list[dict[str, Any]],
    records: list[dict[str, Any]],
    *,
    eos: bool = False,
) -> bytes:
    """Encode metadata, channels, and records into a BRT1 binary payload."""
    buf = bytearray()
    buf.extend(telemetry_store.pack_brt1_chunk(0x01, b'BRT1'))
    meta_payload = json.dumps({'metadata': metadata, 'channels': channels}).encode('utf-8')
    buf.extend(telemetry_store.pack_brt1_chunk(0x02, meta_payload))

    if records:
        m = len(channels)
        channel_names = [c['name'] for c in channels]
        scales = [float(c['scale']) for c in channels]

        def _val(rec: dict[str, Any], name: str) -> float:
            v = rec.get(name)
            return math.nan if v is None else float(v)

        first_vals = [_val(records[0], name) for name in channel_names]
        buf.extend(telemetry_store.pack_brt1_chunk(0x03, struct.pack(f'<{m}d', *first_vals)))
        prev_values = list(first_vals)

        for rec in records[1:]:
            curr_vals = [_val(rec, name) for name in channel_names]
            need_keyframe = any(
                math.isnan(prev_values[j]) and not math.isnan(curr_vals[j])
                for j in range(m)
            )
            if need_keyframe:
                buf.extend(telemetry_store.pack_brt1_chunk(0x03, struct.pack(f'<{m}d', *curr_vals)))
                prev_values = list(curr_vals)
            else:
                deltas: list[int] = []
                for j in range(m):
                    c_val = curr_vals[j]
                    p_val = prev_values[j]
                    if math.isnan(c_val):
                        deltas.append(-32768)
                    else:
                        base = 0.0 if math.isnan(p_val) else p_val
                        d = int(round((c_val - base) / scales[j]))
                        d = max(-32767, min(32767, d))
                        deltas.append(d)
                        curr_vals[j] = base + d * scales[j]
                buf.extend(telemetry_store.pack_brt1_chunk(0x04, struct.pack(f'<{m}h', *deltas)))
                prev_values = list(curr_vals)

    if eos:
        buf.extend(telemetry_store.pack_brt1_chunk(0xFF, b''))
    return bytes(buf)


class _DummyCursor:
    def __init__(self, conn: '_DummyConn') -> None:
        self._conn = conn

    def execute(self, query: str, params: Any = None) -> None:
        if 'DELETE FROM sessions' in query and params:
            self._conn.deleted_sessions.append(params[0])

    def fetchall(self) -> list[tuple[str, ...]]:
        return [(sid,) for sid in self._conn.stale_ids]

    def fetchone(self) -> None:
        return None

    def __enter__(self) -> '_DummyCursor':
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        pass


class _DummyConn:
    def __init__(self, stale_ids: list[str] | None = None) -> None:
        self.stale_ids = stale_ids or []
        self.deleted_sessions: list[str] = []

    def cursor(self) -> _DummyCursor:
        return _DummyCursor(self)

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass


class _SmallChunkStream:
    def __init__(self, data: bytes, chunk_size: int = 7) -> None:
        self._data = data
        self._chunk_size = chunk_size
        self._pos = 0

    def read(self, size: int = -1) -> bytes:
        if self._pos >= len(self._data):
            return b''
        n = min(self._chunk_size, len(self._data) - self._pos)
        chunk = self._data[self._pos:self._pos + n]
        self._pos += n
        return chunk


def _post_stream(
    client: Any,
    data: bytes | str | None = None,
    *,
    key: str | None = 'test_key',
    headers: dict[str, str] | None = None,
    input_stream: Any = None,
) -> Any:
    req_headers = dict(headers or {})
    if key is not None:
        req_headers.setdefault('X-API-Key', key)
    kwargs: dict[str, Any] = {'headers': req_headers, 'environ_base': _REMOTE}
    if input_stream is not None:
        kwargs['input_stream'] = input_stream
    elif data is not None:
        kwargs['data'] = data
    return client.post('/api/upload/stream', **kwargs)


def _post_files(
    client: Any,
    data: dict[str, Any],
    *,
    key: str | None = 'test_key',
) -> Any:
    req_headers = {'X-API-Key': key} if key is not None else {}
    return client.post(
        '/api/upload/files',
        data=data,
        content_type='multipart/form-data',
        headers=req_headers,
        environ_base=_REMOTE,
    )


def _read_lines(reader: StreamingByteReader) -> list[str]:
    lines: list[str] = []
    while (line := reader.readline()) is not None:
        lines.append(line)
    return lines


# ---------------------------------------------------------------------------
# 1. StreamingByteReader & BRT1 Codec Unit Tests
# ---------------------------------------------------------------------------


def test_streaming_byte_reader_text_and_compression() -> None:
    text = 'Track name,Rowrah\nDate,2026-05-10\nTime,14:30:00\nNo newline at end'
    expected = ['Track name,Rowrah\n', 'Date,2026-05-10\n', 'Time,14:30:00\n', 'No newline at end']
    raw = text.encode('utf-8')
    gz = gzip.compress(raw)
    br = brotli.compress(raw)
    deflated = zlib.compress(raw)

    assert _read_lines(StreamingByteReader(io.BytesIO(raw))) == expected
    assert _read_lines(StreamingByteReader(io.BytesIO(gz), content_encoding='gzip')) == expected
    assert _read_lines(StreamingByteReader(io.BytesIO(deflated), content_encoding='deflate')) == expected
    assert _read_lines(StreamingByteReader(io.BytesIO(br), content_encoding='br')) == expected
    assert _read_lines(StreamingByteReader(io.BytesIO(br), content_encoding='brotli')) == expected
    assert _read_lines(StreamingByteReader(_SmallChunkStream(gz, 7), content_encoding='gzip')) == expected
    assert _read_lines(StreamingByteReader(_SmallChunkStream(br, 7), content_encoding='br')) == expected

    # Multi-member gzip and deflate concatenation
    multi_gz = gzip.compress(b'Line1\n') + gzip.compress(b'Line2\n')
    assert _read_lines(StreamingByteReader(io.BytesIO(multi_gz), content_encoding='gzip')) == ['Line1\n', 'Line2\n']
    multi_deflate = zlib.compress(b'Line1\n') + zlib.compress(b'Line2\n')
    assert _read_lines(StreamingByteReader(io.BytesIO(multi_deflate), content_encoding='deflate')) == [
        'Line1\n', 'Line2\n'
    ]

    with pytest.raises(BadRequest, match='Unsupported Content-Encoding'):
        StreamingByteReader(io.BytesIO(b'abc'), content_encoding='zstd')

    with pytest.raises(BadRequest, match='Decompression error'):
        StreamingByteReader(io.BytesIO(b'not a gzip stream'), content_encoding='gzip').readline()

    with pytest.raises(BadRequest, match='Decompression error'):
        _read_lines(StreamingByteReader(io.BytesIO(br[:len(br) // 2]), content_encoding='br'))

    with patch('upload_handlers.MAX_METADATA_SIZE', 1000):
        with pytest.raises(BadRequest, match='exceeds maximum size limit'):
            StreamingByteReader(io.BytesIO(b'A' * 1001)).readline()

        gz_bomb_reader = StreamingByteReader(io.BytesIO(gzip.compress(b'A' * 100_000)), content_encoding='gzip')
        with pytest.raises(BadRequest, match='exceeds maximum size limit'):
            gz_bomb_reader.readline()
        assert gz_bomb_reader.decompressed_bytes_read == 1001

        br_bomb_reader = StreamingByteReader(io.BytesIO(brotli.compress(b'A' * 100_000)), content_encoding='br')
        with pytest.raises(BadRequest, match='exceeds maximum size limit'):
            br_bomb_reader.readline()
        assert 1001 <= br_bomb_reader.decompressed_bytes_read <= 40_000

    bad_utf8_gz = gzip.compress(b'\xff\xfe\xfd\n')
    with pytest.raises(BadRequest, match='Invalid UTF-8 encoding'):
        StreamingByteReader(io.BytesIO(bad_utf8_gz), content_encoding='gzip').readline()


def test_streaming_byte_reader_binary_and_chunks() -> None:
    reader = StreamingByteReader(io.BytesIO(b'ABCDEFGHIJ0123456789'))
    assert reader.peek(4) == b'ABCD'
    assert reader.peek(10) == b'ABCDEFGHIJ'
    assert reader.read_exact(4) == b'ABCD'
    assert reader.peek(4) == b'EFGH'
    assert reader.read_exact(6) == b'EFGHIJ'
    assert reader.read_exact(10) == b'0123456789'
    assert reader.read_exact(5) == b''
    assert reader.peek(5) == b''

    chunk1 = telemetry_store.pack_brt1_chunk(0x01, b'BRT1')
    chunk2 = telemetry_store.pack_brt1_chunk(0x02, b'{}')
    c_reader = StreamingByteReader(io.BytesIO(chunk1 + chunk2))
    assert c_reader.read_chunk() == (0x01, b'BRT1')
    assert c_reader.read_chunk() == (0x02, b'{}')
    assert c_reader.read_chunk() is None
    assert list(StreamingByteReader(io.BytesIO(chunk1 + chunk2)).read_chunks()) == [
        (0x01, b'BRT1'),
        (0x02, b'{}'),
    ]

    with pytest.raises(BadRequest, match='Truncated BRT1 chunk header'):
        StreamingByteReader(io.BytesIO(b'\x04\x00')).read_chunk()
    with pytest.raises(BadRequest, match='Truncated BRT1 chunk payload'):
        StreamingByteReader(io.BytesIO(b'\x05\x00\x01AB')).read_chunk()


def test_brt1_header_and_record_decoding() -> None:
    meta = {
        'Track name': 'Rowrah',
        'Date': '2026-05-10',
        'Time': '14:30:00',
        'Driver name': 'Driver A',
        'League': 'kartsim',
        'Class': 'cadet',
        'Session': 'Practice',
    }
    channels = [
        {'name': 'Time', 'scale': 0.001},
        {'name': 'Speed', 'scale': 0.01},
        {'name': 'Lap', 'scale': 1.0},
    ]

    # Valid multi-row delta chunk + NaN sentinel + keyframe recovery + EOS
    buf = bytearray()
    buf.extend(telemetry_store.pack_brt1_chunk(0x01, b'BRT1'))
    buf.extend(telemetry_store.pack_brt1_chunk(
        0x02, json.dumps({'metadata': meta, 'channels': channels}).encode('utf-8')
    ))
    buf.extend(telemetry_store.pack_brt1_chunk(0x03, struct.pack('<3d', 0.0, 10.0, 1.0)))
    # Multi-row 0x04 chunk: row1 valid, row2 Speed=NaN (-32768)
    deltas_2 = struct.pack('<3h', 10, 50, 0) + struct.pack('<3h', 10, -32768, 0)
    buf.extend(telemetry_store.pack_brt1_chunk(0x04, deltas_2))
    # Keyframe recovery + EOS
    buf.extend(telemetry_store.pack_brt1_chunk(0x03, struct.pack('<3d', 0.03, 12.0, 2.0)))
    buf.extend(telemetry_store.pack_brt1_chunk(0xFF, b''))

    reader = StreamingByteReader(io.BytesIO(bytes(buf)))
    parsed_meta, ch_names, ch_scales = upload_handlers.parse_brt1_stream_header(reader)
    assert parsed_meta.track_name == 'Rowrah'
    assert ch_names == ['Time', 'Speed', 'Lap']
    assert ch_scales == [0.001, 0.01, 1.0]

    decoded = list(upload_handlers.iter_brt1_records(
        reader, parsed_meta.session_start_datetime, ch_names, ch_scales
    ))
    assert decoded == [
        {'Time': '2026-05-10T14:30:00.000Z', 'Speed': 10.0, 'Lap': '1'},
        {'Time': '2026-05-10T14:30:00.010Z', 'Speed': 10.5, 'Lap': '1'},
        {'Time': '2026-05-10T14:30:00.020Z', 'Speed': '', 'Lap': '1'},
        {'Time': '2026-05-10T14:30:00.030Z', 'Speed': 12.0, 'Lap': '2'},
    ]

    # Header error cases
    magic = telemetry_store.pack_brt1_chunk(0x01, b'BRT1')
    bad_headers: list[tuple[bytes, str]] = [
        (telemetry_store.pack_brt1_chunk(0x01, b'NOPE'), 'Invalid BRT1 magic chunk'),
        (magic, 'Truncated BRT1 metadata chunk header'),
        (magic + telemetry_store.pack_brt1_chunk(0x03, b''), 'Expected BRT1 metadata chunk'),
        (magic + telemetry_store.pack_brt1_chunk(0x02, b'{bad'), 'Invalid JSON in BRT1 metadata chunk'),
        (
            magic + telemetry_store.pack_brt1_chunk(0x02, json.dumps({'metadata': meta, 'channels': []}).encode()),
            'non-empty channels list',
        ),
        (
            magic + telemetry_store.pack_brt1_chunk(
                0x02, json.dumps({'metadata': meta, 'channels': [{'name': 'Time'}]}).encode()
            ),
            'must have "name" and "scale"',
        ),
        (
            magic + telemetry_store.pack_brt1_chunk(
                0x02, json.dumps({'metadata': meta, 'channels': [{'name': 'Time', 'scale': 0}]}).encode()
            ),
            'Channel scale must be positive',
        ),
        (
            magic + telemetry_store.pack_brt1_chunk(
                0x02, json.dumps({'metadata': meta, 'channels': [{'name': 'Time', 'scale': 'nan'}]}).encode()
            ),
            'Channel scale must be positive',
        ),
    ]
    for payload_bytes, match in bad_headers:
        with pytest.raises(BadRequest, match=match):
            upload_handlers.parse_brt1_stream_header(StreamingByteReader(io.BytesIO(payload_bytes)))

    # Record decoding error cases
    start_dt = datetime.datetime(2026, 5, 10, 14, 30)
    bad_records: list[tuple[bytes, str]] = [
        (telemetry_store.pack_brt1_chunk(0x03, b'\x00' * 8), 'Invalid chunk length'),
        (telemetry_store.pack_brt1_chunk(0x04, b'\x00' * 3), 'Invalid chunk length'),
        (telemetry_store.pack_brt1_chunk(0x77, b'\x00\x00'), 'Unknown BRT1 chunk type'),
    ]
    for payload_bytes, match in bad_records:
        r = StreamingByteReader(io.BytesIO(payload_bytes))
        with pytest.raises(BadRequest, match=match):
            list(upload_handlers.iter_brt1_records(r, start_dt, ['Time', 'Speed'], [0.001, 0.01]))


# ---------------------------------------------------------------------------
# 2. Metadata Parsing, Track Resolution & Pure Utility Unit Tests
# ---------------------------------------------------------------------------


def test_parse_metadata_rows_and_json() -> None:
    full_meta = {
        'Track name': 'Monza',
        'Date': '2026-10-22',
        'Time': '08:56:35.250',
        'Driver name': 'Driver A',
        'League': 'acevo',
        'Class': 'Ferrari SF25',
        'Session': 'Practice',
        'Session ID': 'practice_1',
        'stream': 'gaze',
        'kart_number': '12',
        'Conditions': 'Dry',
        'Temperature': '18.0',
        'Weather': 'Sunny',
        'Distance to rear axle': 1.5,
        'Track configuration': 'GP',
        'Track Origin Latitude': '45.61389',
        'Track Origin Longitude': '9.28624',
        'Track Origin Heading': '180.5',
        'camera_projection': {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]},
    }
    parsed_json = parse_json_metadata(full_meta)
    assert parsed_json.session_id == 'practice_1'
    assert parsed_json.stream == 'gaze'
    assert parsed_json.subsecond_us == 250000
    assert parsed_json.distance_to_rear_axle == 1.5
    assert parsed_json.track_configuration == 'GP'
    assert parsed_json.origin is not None
    assert (parsed_json.origin.lat, parsed_json.origin.lon, parsed_json.origin.heading) == (
        45.61389, 9.28624, 180.5
    )
    assert parsed_json.camera_projection == {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}

    # CSV rows including invalid Distance to rear axle -> None, legacy camera headers
    base_rows = [
        ['Track name', 'Rowrah'],
        ['Date', '2026-05-10'],
        ['Time', '14:30:00'],
        ['Driver name', 'Driver A'],
        ['League', 'club100'],
        ['Class', 'cadet'],
        ['Session', 'Practice'],
    ]
    parsed_min = parse_csv_metadata_rows(base_rows)
    assert parsed_min.distance_to_rear_axle is None
    assert parsed_min.track_configuration is None
    assert parsed_min.origin is None

    parsed_legacy_cam = parse_csv_metadata_rows(base_rows + [
        ['Distance to rear axle', 'invalid_num'],
        ['camera_vfov_deg', '50'],
        ['camera_resolution_px', '1920x1080'],
    ])
    assert parsed_legacy_cam.distance_to_rear_axle is None
    assert parsed_legacy_cam.camera_projection == {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}

    # Missing required fields and non-canonical keys
    for missing_key, match in [
        ('League', 'League is missing'),
        ('Class', 'Class is missing'),
        ('Track name', 'Track name is missing'),
        ('Session', 'Session is missing'),
        ('Date', 'Date/Time is missing'),
        ('Time', 'Date/Time is missing'),
        ('Driver name', 'Driver name is missing'),
    ]:
        bad = {k: v for k, v in full_meta.items() if k != missing_key}
        with pytest.raises(BadRequest, match=match):
            parse_json_metadata(bad)

    bad_driver_key = dict(full_meta)
    del bad_driver_key['Driver name']
    bad_driver_key['driver_name'] = 'Driver A'
    with pytest.raises(BadRequest, match='Driver name is missing'):
        parse_json_metadata(bad_driver_key)

    bad_class_key = dict(full_meta)
    del bad_class_key['Class']
    bad_class_key['class_name'] = 'cadet'
    with pytest.raises(BadRequest, match='Class is missing'):
        parse_json_metadata(bad_class_key)

    bad_date = dict(full_meta, Date='invalid-date')
    with pytest.raises(BadRequest) as exc_dt:
        parse_json_metadata(bad_date)
    assert str(exc_dt.value.description) == session_time.INVALID_FORMAT_MESSAGE

    with pytest.raises(BadRequest, match='Invalid Session ID'):
        parse_csv_metadata_rows(base_rows + [['Session ID', '../evil']])
    with pytest.raises(BadRequest, match='Invalid Track Origin Latitude'):
        parse_csv_metadata_rows(base_rows + [['Track Origin Latitude', 'bad']])
    with pytest.raises(BadRequest, match='Invalid Track Origin Longitude'):
        parse_csv_metadata_rows(base_rows + [['Track Origin Longitude', 'nan']])
    with pytest.raises(BadRequest, match='Invalid Track Origin Heading'):
        parse_csv_metadata_rows(base_rows + [['Track Origin Heading', 'inf']])
    with pytest.raises(BadRequest, match='Invalid stream name'):
        parse_csv_metadata_rows(base_rows + [['stream', 'primary']])


def test_parse_streamed_csv_records() -> None:
    csv_text = _make_csv([
        '2026-05-10T14:30:00.000Z,54.123,-3.123,10.0,1',
        'short_row',
        '2026-05-10T14:30:00.100Z,54.124,-3.124,11.0,1',
    ])
    records, meta_dict = upload_handlers.parse_streamed_csv_records(csv_text)
    assert len(records) == 2
    assert records[0]['Speed'] == '10.0'
    assert records[1]['Speed'] == '11.0'
    assert meta_dict['track_name'] == 'Rowrah'
    assert meta_dict['driver_name'] == 'Driver A'


def test_create_track_origin_and_resolve_track() -> None:
    assert upload_handlers.create_track_origin('acevo', 'Monza', None, None) is None
    assert upload_handlers.create_track_origin('kartsim', 'Buckmore Park', 51.3, None) is None

    expected_corr = assetto_corsa.get_track_origin('Monza').correction
    for league in ('acevo', 'ac'):
        origin_ac = upload_handlers.create_track_origin(league, 'Monza', 45.61389, 9.28624, 0.0)
        assert isinstance(origin_ac, assetto_corsa.AssettoCorsaTrackOrigin)
        assert origin_ac.correction == expected_corr

        with pytest.raises(NotFound, match="Unknown track: 'Unknown Track'"):
            upload_handlers.create_track_origin(league, 'Unknown Track', 45.61389, 9.28624, 0.0)

    origin_rf = upload_handlers.create_track_origin('kartsim', 'Buckmore Park', 51.34, 0.50, 1.5)
    assert isinstance(origin_rf, rfactor.RFactorTrackOrigin)
    assert (origin_rf.lat, origin_rf.lon, origin_rf.heading) == (51.34, 0.50, 1.5)

    # Coordinate convention sanity checks: rFactor (+Z=North, +X=East), AC (-Z=North, +Z=South)
    rf_zero = rfactor.RFactorTrackOrigin(lat=45.0, lon=9.0, heading=0.0)
    lat_n, lon_n = rf_zero.to_gps(x=0.0, z=1000.0)
    assert lat_n > 45.0 and abs(lon_n - 9.0) < 1e-6
    lat_e, lon_e = rf_zero.to_gps(x=1000.0, z=0.0)
    assert abs(lat_e - 45.0) < 1e-6 and lon_e > 9.0

    ac_zero = assetto_corsa.AssettoCorsaTrackOrigin(lat=45.0, lon=9.0, heading=0.0)
    assert ac_zero.to_gps(x=0.0, z=-1000.0)[0] > 45.0
    assert ac_zero.to_gps(x=0.0, z=1000.0)[0] < 45.0

    # resolve_track
    assert upload_handlers.resolve_track('') == (None, '')
    with patch('upload_handlers.db.get_track', return_value={'track_name': 'Monza'}) as mock_gt:
        assert upload_handlers.resolve_track('Monza') == ({'track_name': 'Monza'}, 'Monza')
        mock_gt.assert_called_once_with('Monza')
    with patch('upload_handlers.db.get_track', return_value={'track_name': 'Monza GP'}) as mock_gt:
        assert upload_handlers.resolve_track('Monza', 'GP') == ({'track_name': 'Monza GP'}, 'Monza GP')
        mock_gt.assert_called_once_with('Monza GP')
    with patch(
        'upload_handlers.db.get_track',
        side_effect=lambda name: {'track_name': 'Monza'} if name == 'Monza' else None,
    ) as mock_gt:
        info, resolved = upload_handlers.resolve_track('Monza', 'UnknownConfig')
        assert (info, resolved) == ({'track_name': 'Monza'}, 'Monza')
        assert [c[0][0] for c in mock_gt.call_args_list] == ['Monza UnknownConfig', 'Monza']
    with patch('upload_handlers.db.get_track', return_value=None):
        assert upload_handlers.resolve_track('UnknownTrack', 'GP') == (None, 'UnknownTrack')


def test_coordinate_reference_and_bounds() -> None:
    track_cl = {
        'center_line': [
            {'lat': 54.551, 'lon': -3.442, 'dist': 0.0},
            {'lat': 54.552, 'lon': -3.443, 'dist': 100.0},
        ]
    }
    ref_lat, ref_lon, max_dist = upload_handlers.get_track_coordinate_reference(track_cl, [], [])
    assert ref_lat is not None and ref_lon is not None
    assert math.isclose(ref_lat, 54.5515, rel_tol=1e-4)
    assert math.isclose(ref_lon, -3.4425, rel_tol=1e-4)
    assert max_dist == 5000.0

    assert upload_handlers.is_coordinate_within_bounds(54.551, -3.442, ref_lat, ref_lon, max_dist)
    assert not upload_handlers.is_coordinate_within_bounds(83.7, 73.2, ref_lat, ref_lon, max_dist)
    assert not upload_handlers.is_coordinate_within_bounds(0.0, 0.0, ref_lat, ref_lon, max_dist)
    assert not upload_handlers.is_coordinate_within_bounds(float('nan'), -3.442, ref_lat, ref_lon, max_dist)
    assert not upload_handlers.is_coordinate_within_bounds(95.0, -3.442, None, None, max_dist)

    # Track origin reference fallback
    ref_o_lat, ref_o_lon, ref_o_max = upload_handlers.get_track_coordinate_reference(
        {'origin': {'lat': 51.3, 'lon': 0.5}}, [], []
    )
    assert (ref_o_lat, ref_o_lon, ref_o_max) == (51.3, 0.5, 5000.0)

    # Median fallback and empty fallback
    lats = [54.551, 54.552, 54.553, 83.7]
    lons = [-3.442, -3.443, -3.441, 73.2]
    ref_m_lat, ref_m_lon, max_m = upload_handlers.get_track_coordinate_reference({}, lats, lons)
    assert ref_m_lat is not None and ref_m_lon is not None
    assert math.isclose(ref_m_lat, 54.552, rel_tol=1e-3)
    assert math.isclose(ref_m_lon, -3.442, rel_tol=1e-3)
    assert upload_handlers.is_coordinate_within_bounds(54.551, -3.442, ref_m_lat, ref_m_lon, max_m)
    assert not upload_handlers.is_coordinate_within_bounds(83.7, 73.2, ref_m_lat, ref_m_lon, max_m)
    assert upload_handlers.get_track_coordinate_reference({}, [], []) == (None, None, 0.0)


def test_is_lap_valid_unit() -> None:
    assert upload_handlers.is_lap_valid(np.array([]), [], 1000.0) is False

    turns = [{'start': 100.0, 'end': 150.0}, {'start': 500.0, 'end': 550.0}]
    full = np.linspace(0.0, 995.0, 200)
    assert upload_handlers.is_lap_valid(full, turns, 1000.0) is True
    assert upload_handlers.is_lap_valid(np.linspace(50.0, 995.0, 100), turns, 1000.0) is False
    assert upload_handlers.is_lap_valid(np.linspace(0.0, 900.0, 100), turns, 1000.0) is False
    # Skipped turn 2 (500..550)
    missed_turn = np.concatenate([np.linspace(0.0, 400.0, 50), np.linspace(600.0, 995.0, 50)])
    assert upload_handlers.is_lap_valid(missed_turn, turns, 1000.0) is False
    # Wrap-around turn (start > end)
    wrap_turns = [{'start': 980.0, 'end': 20.0}]
    assert upload_handlers.is_lap_valid(np.array([10.0, 990.0]), wrap_turns, 1000.0) is True

    # Without turns
    assert upload_handlers.is_lap_valid(np.linspace(5.0, 920.0, 100), [], 1000.0) is True
    assert upload_handlers.is_lap_valid(np.linspace(5.0, 800.0, 100), [], 1000.0) is False
    assert upload_handlers.is_lap_valid(np.linspace(50.0, 995.0, 100), [], 1000.0) is False


def test_is_lap_valid_llandow_session() -> None:
    """Verify lap splitting and lap validity for Llandow telemetry session (testdata/llandow.csv)."""
    testdata_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), '..', 'testdata', 'llandow.csv')
    )
    with open(testdata_path, 'r', encoding='utf-8') as f:
        content = f.read()

    records, _ = upload_handlers.parse_streamed_csv_records(content)
    rows = list(csv.reader(content.splitlines()))
    blank_idx = next(
        i for i, r in enumerate(rows)
        if not r or all(cell.strip() == '' for cell in r)
    )
    session_info = parse_csv_metadata_rows(rows[:blank_idx])

    df_telemetry, _, _ = upload_handlers.process_telemetry_derivative_data(
        records, session_info, config['data_dir']
    )

    db._track_mappings = None
    track_data = db.get_track(session_info.track_name)
    assert track_data is not None, f'Track data for {session_info.track_name!r} should exist'
    turns = track_data.get('turns', [])
    lap_length = float(track_data.get('lap_length', 1000.0))

    lap_numbers = sorted(df_telemetry['Lap'].astype(int).unique())
    assert len(lap_numbers) >= 14, f'Expected at least 14 laps, got {len(lap_numbers)}'

    validity = {
        lap_num: upload_handlers.is_lap_valid(
            df_telemetry[df_telemetry['Lap'].astype(int) == lap_num]['Lap Distance'].astype(float).values,
            turns,
            lap_length,
        )
        for lap_num in lap_numbers
    }

    for lap_num in range(2, 14):
        assert validity[lap_num] is True, f'Lap {lap_num} should be valid'
    assert validity[14] is False, 'Lap 14 (cutthrough shortcut) should be invalid'
    if 15 in validity:
        assert validity[15] is False, 'Lap 15 (carpark section) should be invalid'


def test_scalar_and_wetness_helpers() -> None:
    assert upload_handlers.infer_conditions_from_avg_track_wetness([{'Speed': '10'}]) is None
    assert upload_handlers.infer_conditions_from_avg_track_wetness([{'Avg Track Wetness': '0.01'}]) == 'Dry'
    assert upload_handlers.infer_conditions_from_avg_track_wetness([{'Avg Track Wetness': '0.05'}]) == 'Damp'
    assert upload_handlers.infer_conditions_from_avg_track_wetness([{'Avg Track Wetness': '0.25'}]) == 'Wet'

    assert upload_handlers.parse_optional_float('1.5') == 1.5
    assert upload_handlers.parse_optional_float('nan') is None
    assert upload_handlers.parse_optional_float('') is None
    assert upload_handlers.parse_optional_float(float('nan')) is None

    assert math.isnan(upload_handlers.parse_coordinate(0.0))
    assert math.isnan(upload_handlers.parse_coordinate('0.0'))
    assert math.isnan(upload_handlers.parse_coordinate(''))
    assert upload_handlers.parse_coordinate('51.5') == 51.5

    assert upload_handlers.safe_float('bad', 3.0) == 3.0
    assert upload_handlers.safe_float('', 2.0) == 2.0
    assert upload_handlers.to_naive_datetime('') is None
    assert upload_handlers.to_naive_datetime('2026-05-10T14:30:00Z') == pd.Timestamp('2026-05-10 14:30:00')


def test_merge_driver_summary(tmp_path: Path) -> None:
    summary_path = str(tmp_path / 'session.csv')
    base_cols = ['Pos', 'Positions Gained', 'No', 'Name', 'Laps', 'Time', '', 'Avg Speed', 'Gap', 'Best', 'On']
    cols_2 = base_cols + ['Lap 1', 'Lap 2']
    cols_3 = base_cols + ['Lap 1', 'Lap 2', 'Lap 3']

    df_a = pd.DataFrame(
        [['1', '0', '10', 'Driver A', '2', '', '', '', '', '54.000', '1', '54.000', '55.000']],
        columns=cols_2,
    )
    merged1 = merge_driver_summary(summary_path, df_a)
    assert len(merged1) == 1
    assert (merged1['Pos'].iloc[0], merged1['Name'].iloc[0], merged1['Gap'].iloc[0]) == ('1', 'Driver A', '')
    merged1.to_csv(summary_path, index=False)

    # Empty update returns existing summary unchanged
    assert len(merge_driver_summary(summary_path, pd.DataFrame())) == 1

    # Driver B faster (53.000) with 3 laps -> takes P1, Driver A gets +1.000 gap
    df_b = pd.DataFrame(
        [['1', '0', '12', 'Driver B', '3', '', '', '', '', '53.000', '2', '53.500', '53.000', '53.800']],
        columns=cols_3,
    )
    merged2 = merge_driver_summary(summary_path, df_b)
    assert list(merged2['Name']) == ['Driver B', 'Driver A']
    assert list(merged2['Pos']) == ['1', '2']
    assert list(merged2['Gap']) == ['', '+1.000']
    assert (merged2['Lap 3'].iloc[0], merged2['Lap 3'].iloc[1]) == ('53.800', '')
    merged2.to_csv(summary_path, index=False)

    # Driver A updates with empty 'No' and faster 52.500 -> preserves kart No '10' and takes P1
    df_a_up = pd.DataFrame(
        [['1', '0', '', 'Driver A', '3', '', '', '', '', '52.500', '3', '54.000', '55.000', '52.500']],
        columns=cols_3,
    )
    merged3 = merge_driver_summary(summary_path, df_a_up)
    assert list(merged3['Name']) == ['Driver A', 'Driver B']
    assert merged3['No'].iloc[0] == '10'
    assert list(merged3['Gap']) == ['', '+0.500']
    merged3.to_csv(summary_path, index=False)

    # Driver C without a valid Best time ranks last with empty Gap
    df_c = pd.DataFrame(
        [['1', '0', '99', 'Driver C', '1', '', '', '', '', '', '', '']],
        columns=base_cols + ['Lap 1'],
    )
    merged4 = merge_driver_summary(summary_path, df_c)
    assert list(merged4['Name']) == ['Driver A', 'Driver B', 'Driver C']
    assert merged4['Gap'].iloc[2] == ''


def test_inherit_existing_driver_metadata(tmp_path: Path) -> None:
    stem = '14_30_practice_driver_a'

    # 1. From primary.brtc
    tel_brtc = tmp_path / 'from_brtc'
    tel_brtc.mkdir()
    telemetry_brtc.write_brtc(
        telemetry_store.primary_brtc_path(str(tel_brtc), stem),
        columns={'Time': np.array([0.0, 0.1])},
        metadata={
            'distance_to_rear_axle': 1.45,
            'track_configuration': 'GP',
            'track_origin_lat': 45.6,
            'track_origin_lon': 9.2,
            'track_origin_heading': 12.0,
            'camera_projection': {'vfov_deg': 52.0, 'resolution_px': [1920, 1080]},
        },
    )
    meta1 = _make_session_meta(league='kartsim', track_name='Monza', track_configuration='Short')
    upload_handlers._inherit_existing_driver_metadata(meta1, str(tel_brtc), stem)
    assert meta1.distance_to_rear_axle == 1.45
    assert meta1.track_configuration == 'Short'  # Explicit incoming value preserved
    assert meta1.origin is not None and meta1.origin.lat == 45.6
    assert meta1.camera_projection == {'vfov_deg': 52.0, 'resolution_px': [1920, 1080]}

    # 2. From .active/_primary/*.brt1
    tel_seg = tmp_path / 'from_seg'
    seg_path = telemetry_store.create_active_segment_path(str(tel_seg), stem, '')
    enc = telemetry_store.BRT1SegmentEncoder(
        seg_path,
        {
            'Track name': 'Monza',
            'Date': '2026-05-10',
            'Time': '14:30:00',
            'Driver name': 'Driver A',
            'League': 'kartsim',
            'Class': 'cadet',
            'Session': 'Practice',
            'Distance to rear axle': 1.6,
            'Track configuration': 'National',
        },
        ['Time'],
    )
    enc.append_row([0.0])
    enc.close(write_eos=True)
    meta2 = _make_session_meta()
    upload_handlers._inherit_existing_driver_metadata(meta2, str(tel_seg), stem)
    assert meta2.distance_to_rear_axle == 1.6
    assert meta2.track_configuration == 'National'

    # 3. From legacy CSV
    tel_csv = tmp_path / 'from_csv'
    tel_csv.mkdir()
    Path(telemetry_store.legacy_csv_path(str(tel_csv), stem)).write_text(
        'Track name,Monza\n'
        'Distance to rear axle,1.35\n'
        'Track configuration,Club\n'
        'Track Origin Latitude,51.34\n'
        'Track Origin Longitude,0.5\n'
        'Track Origin Heading,5.0\n'
        'camera_vfov_deg,48\n'
        'camera_resolution_px,1280x720\n'
        '\nTime,Speed\n2026-05-10T14:30:00Z,10.0\n',
        encoding='utf-8',
    )
    meta3 = _make_session_meta()
    upload_handlers._inherit_existing_driver_metadata(meta3, str(tel_csv), stem)
    assert meta3.distance_to_rear_axle == 1.35
    assert meta3.track_configuration == 'Club'
    assert meta3.origin is not None and meta3.origin.heading == 5.0
    assert meta3.camera_projection == {'vfov_deg': 48.0, 'resolution_px': [1280, 720]}


# ---------------------------------------------------------------------------
# 3. Telemetry Derivative Processing, Gyro Physics & Columnar Summary Tests
# ---------------------------------------------------------------------------


def test_compute_gyro_rear_slip_angle() -> None:
    # Empty and all-NaN gyro
    h_empty, s_empty = upload_handlers.compute_gyro_rear_slip_angle([], np.zeros(0), np.zeros(0), 1.5)
    assert len(h_empty) == 0 and len(s_empty) == 0

    nan_recs = [{'Time': f'2026-05-10T14:30:0{i}.000Z', 'Yaw Rate': 'nan'} for i in range(3)]
    _, s_all_nan = upload_handlers.compute_gyro_rear_slip_angle(nan_recs, np.full(3, 90.0), np.full(3, 10.0), 1.5)
    assert np.all(np.isnan(s_all_nan))

    # Straight line: heading matches course (90 deg), slip ~0
    straight_recs = [
        {'Time': f'2026-05-10T14:30:{i:02d}.000Z', 'Yaw Rate': '0.0', 'GForceLat': '0.0'}
        for i in range(10)
    ]
    heading, slip = upload_handlers.compute_gyro_rear_slip_angle(
        straight_recs, np.full(10, 90.0), np.full(10, 10.0), 1.5
    )
    assert np.allclose(heading, 90.0, atol=1e-4)
    assert np.allclose(slip, 0.0, atol=1e-4)

    # Cornering lever-arm compensation: L=1.0 eliminates ~5.71 deg false slip vs L=0.0
    heading_ref = 90.0
    omega_deg = 57.2958
    cam_angle = math.degrees(math.atan2(1.0, 10.0))
    turn_recs = [{'Time': '2026-05-10T14:30:00.000Z', 'Yaw Rate': '0.0', 'GForceLat': '0.0'}]
    course_list = [heading_ref]
    for i in range(1, 10):
        turn_recs.append({
            'Time': f'2026-05-10T14:30:00.{i}00Z',
            'Yaw Rate': str(-omega_deg),
            'GForceLat': '1.0',
        })
        course_list.append(heading_ref + omega_deg * (i * 0.1) + cam_angle)

    _, slip_with_lever = upload_handlers.compute_gyro_rear_slip_angle(
        turn_recs, np.array(course_list), np.full(10, 10.0), distance_to_rear_axle=1.0
    )
    _, slip_no_lever = upload_handlers.compute_gyro_rear_slip_angle(
        turn_recs, np.array(course_list), np.full(10, 10.0), distance_to_rear_axle=0.0
    )
    assert abs(slip_with_lever[-1]) < 0.1
    assert abs(slip_no_lever[-1] - cam_angle) < 0.1

    # Partial NaN/missing gyro points yield NaN and resume cleanly
    gap_recs = [
        {'Time': '2026-05-10T14:30:00.000Z', 'Yaw Rate': '0.0', 'GForceLat': '0.0'},
        {'Time': '2026-05-10T14:30:00.100Z', 'Yaw Rate': '10.0', 'GForceLat': '0.2'},
        {'Time': '2026-05-10T14:30:00.200Z', 'Yaw Rate': '', 'GForceLat': '0.2'},
        {'Time': '2026-05-10T14:30:00.300Z', 'Yaw Rate': 'nan', 'GForceLat': '0.2'},
        {'Time': '2026-05-10T14:30:00.400Z', 'Yaw Rate': '12.0', 'GForceLat': '0.2'},
    ]
    _, gap_slip = upload_handlers.compute_gyro_rear_slip_angle(
        gap_recs, np.full(5, 90.0), np.full(5, 10.0), distance_to_rear_axle=1.0
    )
    assert not np.isnan(gap_slip[1])
    assert np.isnan(gap_slip[2]) and np.isnan(gap_slip[3])
    assert not np.isnan(gap_slip[4])


def test_compute_gyro_forces() -> None:
    empty_res = upload_handlers.compute_gyro_forces([], np.zeros(0), 0.44)
    assert all(len(a) == 0 for a in empty_res)

    nan_recs = [{'Time': f'2026-05-10T14:30:0{i}.000Z', 'Yaw Rate': 'nan'} for i in range(3)]
    nan_res = upload_handlers.compute_gyro_forces(nan_recs, np.full(3, 10.0), 0.44)
    assert all(np.all(np.isnan(a)) for a in nan_res)

    records = [
        {
            'Time': f'2026-05-10T14:30:00.{i}00Z',
            'Yaw Rate': '10.0',
            'GForceLat': '1.0',
            'GForceLon': '0.2',
            'Steering Angle': '5.0',
        }
        for i in range(10)
    ]
    f_yf, f_yr, f_xf, f_xr = upload_handlers.compute_gyro_forces(records, np.full(10, 15.0), 0.44)
    assert len(f_yf) == 10
    assert 0.35 < f_yf[5] < 0.50
    assert 0.50 < f_yr[5] < 0.65
    assert np.isclose(f_yf[5] + f_yr[5], 1.0, atol=1e-3)
    assert f_xf[5] < 0.0
    assert np.isclose(f_xf[5] + f_xr[5], 0.2, atol=1e-3)

    # Kinematic fallback when GForceLat / Steering Angle absent
    fallback_recs = [{'Time': f'2026-05-10T14:30:00.{i}00Z', 'Yaw Rate': '20.0'} for i in range(4)]
    fb_yf, fb_yr, fb_xf, fb_xr = upload_handlers.compute_gyro_forces(fallback_recs, np.full(4, 15.0), None)
    assert np.all(np.isfinite(fb_yf)) and np.all(np.isfinite(fb_yr))
    assert np.all(fb_xf < 0.0) and np.allclose(fb_xf + fb_xr, 0.0, atol=1e-6)


def test_process_derivative_core_formatting_and_metadata() -> None:
    start_dt = datetime.datetime(2026, 6, 6, 21, 35, 51)
    # 1. Dynamic frequency lap timing (100 Hz: Lap 1=100 pts -> 0.990s, Lap 2=200 pts -> 1.990s)
    records_dyn = [
        {
            'Time': (start_dt + datetime.timedelta(milliseconds=idx * 10)).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z',
            'Latitude': 54.123,
            'Longitude': -3.123,
            'Speed': 10.0,
            'Lap': 1 if idx < 100 else 2,
            'LapDistance': float(idx if idx < 100 else idx - 100),
        }
        for idx in range(300)
    ]
    with (patch('upload_handlers.db.get_track', return_value={}),
          patch('upload_handlers.is_lap_valid', return_value=True)):
        _, _, df_sum = upload_handlers.process_telemetry_derivative_data(
            records_dyn, _make_session_meta(session_start_datetime=start_dt), '/tmp'
        )
        assert df_sum['Lap 1'].values[0] == '0.990'
        assert df_sum['Lap 2'].values[0] == '1.990'

    # 2. Missing columns not injected + empty lat/lon strings + gyro formatting + distance_to_rear_axle
    records_fmt = [
        {
            'Time': '2026-09-05T09:21:00.000Z',
            'Latitude': '',
            'Longitude': '',
            'Speed': '',
            'GForceLat': '0.086',
            'GForceLon': '-0.076',
            'Yaw Rate': '15.2345',
            'Pitch Rate': '-2.100',
            'Roll Rate': '0.5',
        },
        {
            'Time': '2026-09-05T09:21:00.100Z',
            'Latitude': '50.8523',
            'Longitude': '-2.5831',
            'Speed': '12.5',
            'GForceLat': '0.12',
            'GForceLon': '0.05',
            'Yaw Rate': '-10.5',
            'Pitch Rate': '0.0',
            'Roll Rate': '-0.2',
        },
    ]
    with patch('upload_handlers.db.get_track', return_value={}):
        df_tel, meta_with_dist, _ = upload_handlers.process_telemetry_derivative_data(
            records_fmt,
            _make_session_meta(track_name='Clay Pigeon', league='fat_pro', distance_to_rear_axle=1.75),
            '/tmp',
        )
    for absent in (
        'Throttle', 'Brake', 'Steering Angle', 'RPS FL', 'Tyre Load FL',
        'Ori Quat X', 'Toe FL', 'Direction of Travel',
    ):
        assert absent not in df_tel.columns
    assert (df_tel.iloc[0]['Latitude'], df_tel.iloc[0]['Longitude']) == ('', '')
    assert float(df_tel.iloc[1]['Latitude']) == 50.8523
    assert float(df_tel.iloc[1]['Longitude']) == -2.5831
    assert (df_tel.iloc[0]['Yaw Rate'], df_tel.iloc[0]['Pitch Rate'], df_tel.iloc[0]['Roll Rate']) == (
        '15.235', '-2.100', '0.500'
    )
    assert meta_with_dist.get('distance_to_rear_axle') == 1.75

    # Without gyro channels or distance_to_rear_axle
    records_min = [{'Time': '2026-09-05T09:21:00.000Z', 'Latitude': '50.8523', 'Longitude': '-2.5831', 'Speed': '12.5'}]
    with patch('upload_handlers.db.get_track', return_value={}):
        df_min, meta_no_dist, _ = upload_handlers.process_telemetry_derivative_data(
            records_min, _make_session_meta(distance_to_rear_axle=None), '/tmp'
        )
    for absent in ('Yaw Rate', 'Pitch Rate', 'Roll Rate'):
        assert absent not in df_min.columns
    assert 'distance_to_rear_axle' not in meta_no_dist

    # 3. TrackOrigin x,z -> GPS + unknown acevo/ac track raises NotFound
    origin = assetto_corsa.AssettoCorsaTrackOrigin(lat=45.61389, lon=9.28624, heading=0.0)
    with patch('upload_handlers.db.get_track', return_value={}):
        df_orig, meta_orig, _ = upload_handlers.process_telemetry_derivative_data(
            [
                {'Time': '2026-10-22T08:56:35.000Z', 'x': '100.0', 'z': '200.0', 'Speed': '50.0'},
                {'Time': '2026-10-22T08:56:35.100Z', 'x': '105.0', 'z': '210.0', 'Speed': '52.0'},
            ],
            _make_session_meta(track_name='Monza', league='acevo', track_configuration='GP', origin=origin),
            '/tmp',
        )
        assert meta_orig['track_configuration'] == 'GP'
        assert (meta_orig['track_origin_lat'], meta_orig['track_origin_lon'], meta_orig['track_origin_heading']) == (
            45.61389, 9.28624, 0.0
        )
        assert float(df_orig['Latitude'].iloc[0]) < 45.61389
        assert float(df_orig['Longitude'].iloc[0]) > 9.28624

        for lg in ('acevo', 'ac'):
            with pytest.raises(NotFound, match="Unknown track: 'Unknown Track'"):
                upload_handlers.process_telemetry_derivative_data(
                    [{'Time': '2026-10-22T08:56:35.000Z', 'x': '10.0', 'z': '20.0', 'Speed': '50.0'}],
                    _make_session_meta(track_name='Unknown Track', league=lg),
                    '/tmp',
                )

    # 4. Outlier coordinate filtering
    track_cl = {
        'center_line': [
            {'lat': 54.551, 'lon': -3.442, 'dist': 0.0},
            {'lat': 54.552, 'lon': -3.443, 'dist': 100.0},
        ]
    }
    outlier_recs = [
        {
            'Time': f'2026-05-10T14:30:0{i}.000Z',
            'Latitude': '83.779642' if i == 0 else f'{54.551 + i * 0.0001:.6f}',
            'Longitude': '73.235724' if i == 0 else f'{-3.442 + i * 0.0001:.6f}',
            'Speed': '10.0',
            'Lap': '1',
        }
        for i in range(5)
    ]
    with patch('upload_handlers.db.get_track', return_value=track_cl):
        df_out, _, _ = upload_handlers.process_telemetry_derivative_data(outlier_recs, _make_session_meta(), '/tmp')
    assert (df_out['Latitude'].iloc[0], df_out['Longitude'].iloc[0]) == ('', '')
    assert df_out['Latitude'].iloc[1] != '' and df_out['Longitude'].iloc[1] != ''


def test_process_derivative_resolves_track_aliases() -> None:
    """Ensure kartsim telemetry with known and alias track names resolves via track_data and computes coordinates."""
    db._track_mappings = None
    records = [
        {'Time': '2026-08-17T18:45:00.000Z', 'x': 10.0, 'z': 20.0, 'GPSSpeed': 15.0, 'Lap': 1},
        {'Time': '2026-08-17T18:45:00.100Z', 'x': 11.0, 'z': 21.0, 'GPSSpeed': 15.2, 'Lap': 1},
    ]
    known_tracks = [
        'Bayford Meadows',
        'Brentwood',
        'Buckmore Park',
        'Clay Pigeon',
        'Dunkeswell Raceway',
        'Ellough Park Kart Circuit',
        'Forest Edge',
        'Fulbeck',
        'GYG Championship Pro Circuit',
        'Llandow',
        'Lydd',
        'Rissington 2026',
        'Rowrah',
        'Rye House Layout 2 2026',
        'South Wales Karting Centre 2026',
    ]

    for track_name in known_tracks:
        session_info = _make_session_meta(
            track_name=track_name,
            class_name='iame_waterswift_restricted_cadet_uk',
            session_start_datetime=datetime.datetime(2026, 8, 17, 18, 45),
        )
        df_telemetry, metadata_json, _ = upload_handlers.process_telemetry_derivative_data(
            records, session_info, config['data_dir']
        )
        assert not df_telemetry.empty
        assert np.all(df_telemetry['Latitude'] != 0.0), f"Latitude is 0 for track '{track_name}'"
        assert np.all(df_telemetry['Longitude'] != 0.0), f"Longitude is 0 for track '{track_name}'"
        if track_name == 'GYG Championship Pro Circuit':
            assert metadata_json['track_name'] == 'Glan Y Gors'


def test_process_derivative_quat_and_toe_slip_angles() -> None:
    # 1. Geodetic Ori Quat bypasses gyro slip even with Yaw Rate and distance_to_rear_axle
    geo_recs = [
        {
            'Time': f'2026-05-10T14:30:0{i}.000Z',
            'Latitude': '54.123',
            'Longitude': '-3.123',
            'Speed': '10.0',
            'Ori Quat X': '0.0',
            'Ori Quat Y': '0.0',
            'Ori Quat Z': '0.0',
            'Ori Quat W': '1.0',
            'Yaw Rate': '50.0',
        }
        for i in range(4)
    ]
    with patch('upload_handlers.db.get_track', return_value={}):
        df_geo, _, _ = upload_handlers.process_telemetry_derivative_data(
            geo_recs, _make_session_meta(distance_to_rear_axle=1.5), '/tmp'
        )
    assert 'Ori Quat X' in df_geo.columns and 'Slip Angle Rear' in df_geo.columns
    assert float(df_geo['Kart Heading'].iloc[0]) == pytest.approx(0.0, abs=0.05)

    # 2. Local Ori Quat rotates using origin alignment
    local_recs = [
        {
            'Time': f'2026-05-10T14:30:0{i}.000Z',
            'Latitude': '51.343',
            'Longitude': '0.501',
            'Speed': '10.0',
            'Local Ori Quat X': '0.0',
            'Local Ori Quat Y': '0.0',
            'Local Ori Quat Z': '0.0',
            'Local Ori Quat W': '1.0',
        }
        for i in range(3)
    ]
    with patch('upload_handlers.db.get_track', return_value={}):
        df_local, _, _ = upload_handlers.process_telemetry_derivative_data(
            local_recs,
            _make_session_meta(track_name='Buckmore Park', origin=rfactor.get_track_origin('Buckmore Park')),
            '/tmp',
        )
    assert float(df_local['Kart Heading'].iloc[0]) == pytest.approx(2.0, abs=0.05)
    assert 'Ori Quat Z' in df_local.columns

    # 3. NED+FRD Ori Quat + Toe wrap around 0 deg (heading=355, course=0 -> rear=+5, toe=+5 -> front=0)
    wrap_recs = [
        {
            'Time': f'2026-11-15T14:00:0{i}.000Z',
            'Latitude': f'{51.0 + i * 0.0001:.6f}',
            'Longitude': '0.000000',
            'Speed': '20.0',
            'Ori Quat X': '0.0',
            'Ori Quat Y': '0.0',
            'Ori Quat Z': str(math.sin(0.5 * math.radians(355.0 if i == 3 else 0.0))),
            'Ori Quat W': str(math.cos(0.5 * math.radians(355.0 if i == 3 else 0.0))),
            'Toe FL': str(math.radians(5.0 if i == 3 else 0.0)),
            'Toe FR': str(math.radians(5.0 if i == 3 else 0.0)),
        }
        for i in range(4)
    ]
    with patch('upload_handlers.db.get_track', return_value={}):
        df_wrap, _, _ = upload_handlers.process_telemetry_derivative_data(wrap_recs, _make_session_meta(), '/tmp')
    assert float(df_wrap.iloc[1]['Slip Angle Rear']) == pytest.approx(0.0, abs=0.05)
    assert float(df_wrap.iloc[1]['Slip Angle Front']) == pytest.approx(0.0, abs=0.05)
    assert float(df_wrap.iloc[3]['Slip Angle Rear']) == pytest.approx(5.0, abs=0.05)
    assert float(df_wrap.iloc[3]['Slip Angle Front']) == pytest.approx(0.0, abs=0.05)


def test_process_derivative_gyro_slip_and_forces_gating() -> None:
    def _run(
        extra_cols: list[dict[str, str]] | None = None,
        *,
        n: int = 5,
        league: str = 'club100',
        distance: float | None = 1.5,
    ) -> pd.DataFrame:
        recs = [
            {
                'Time': f'2026-05-10T14:30:00.{i}00Z',
                'Latitude': f'54.{i}',
                'Longitude': '-3.123',
                'Speed': '15.0',
                'GForceLat': '0.8',
                'GForceLon': '0.1',
            }
            for i in range(n)
        ]
        if extra_cols:
            for rec, ex in zip(recs, extra_cols):
                rec.update(ex)
        meta = _make_session_meta(league=league, distance_to_rear_axle=distance)
        with patch('upload_handlers.db.get_track', return_value={}):
            df, _, _ = upload_handlers.process_telemetry_derivative_data(recs, meta, '/tmp')
        return df

    # 1. Gyro + distance -> slip angle & per-axle forces computed
    df1 = _run([{'Yaw Rate': '12.0'} for _ in range(5)])
    for col in ('Slip Angle Rear', 'Kart Heading', 'Yaw',
                'Lat Force Front', 'Lat Force Rear', 'Long Force Front', 'Long Force Rear'):
        assert col in df1.columns and df1.iloc[-1][col] != ''

    # 2. distance_to_rear_axle=None -> skips slip angle, still computes forces
    df2 = _run([{'Yaw Rate': '15.0'} for _ in range(5)], distance=None)
    assert 'Slip Angle Rear' not in df2.columns or (df2['Slip Angle Rear'] == '').all()
    assert df2.iloc[-1]['Lat Force Front'] != ''

    # 3. No Yaw Rate -> skips both
    df3 = _run()
    assert 'Slip Angle Rear' not in df3.columns
    assert 'Lat Force Front' not in df3.columns

    # 4. All Yaw Rate='nan' -> skips both
    df4 = _run([{'Yaw Rate': 'nan'} for _ in range(5)])
    assert 'Slip Angle Rear' not in df4.columns
    assert 'Lat Force Front' not in df4.columns

    # 5. Partial Yaw Rate='nan' -> blanks only NaN rows
    df5 = _run([
        {'Yaw Rate': '0.0', 'GForceLat': '0.0'},
        {'Yaw Rate': '15.0', 'GForceLat': '0.5'},
        {'Yaw Rate': 'nan', 'GForceLat': '0.5'},
    ], n=3)
    assert df5.iloc[1]['Slip Angle Rear'] != '' and df5.iloc[0]['Lat Force Front'] != ''
    assert df5.iloc[2]['Yaw Rate'] == ''
    assert df5.iloc[2]['Slip Angle Rear'] == ''
    assert df5.iloc[2]['Lat Force Front'] == '' and df5.iloc[2]['Long Force Rear'] == ''

    # 6. Existing Slip Angle Rear (>50%) -> preserved
    df6 = _run([{'Yaw Rate': '50.0', 'Slip Angle Rear': '99.50'} for _ in range(5)])
    assert df6.iloc[0]['Slip Angle Rear'] == '99.50'

    # 7. GoPro dummy 0.00 Lat Force FL/FR + sparse Slip Angle Rear -> allows both
    df7 = _run([
        {
            'Yaw Rate': '12.0',
            'Lat Force FL': '0.00',
            'Lat Force FR': '0.00',
            'Slip Angle Rear': '0.00' if i == 0 else '',
        }
        for i in range(5)
    ])
    for i in range(5):
        assert df7.iloc[i]['Slip Angle Rear'] != ''
        assert df7.iloc[i]['Lat Force Front'] != ''
        assert df7.iloc[i]['Lat Force Rear'] != ''

    # 8. KartSim real per-wheel forces -> blocks per-axle forces
    df8 = _run([
        {'Yaw Rate': '12.0', 'Lat Force FL': '30.5', 'Lat Force FR': '-20.2'}
        for _ in range(5)
    ], league='kartsim')
    assert 'Lat Force Front' not in df8.columns or (df8['Lat Force Front'] == '').all()


def test_process_telemetry_summary_from_columns_matches_derivative_data() -> None:
    """Verify columnar summary computation matches process_telemetry_derivative_data identically."""
    start_dt = datetime.datetime(2026, 11, 20, 18, 30, 36)
    midnight = datetime.datetime(2026, 11, 20)
    track_data = db.get_track('PFI')
    assert track_data is not None and track_data.get('center_line')
    cl = track_data['center_line']
    origin = rfactor.get_track_origin('PFI')

    # Case A: x/z local coordinates + Damp wetness + geographic outlier
    records_xz: list[dict[str, Any]] = []
    time_vals: list[float] = []
    x_vals: list[float] = []
    z_vals: list[float] = []
    wet_vals: list[float] = []
    for lap_idx in range(2):
        for idx, _pt in enumerate(cl[::10]):
            t = start_dt + datetime.timedelta(seconds=lap_idx * 68.0 + idx * 0.2)
            xv = 1e7 if (lap_idx == 0 and idx == 0) else (idx * 3.0) % 120.0
            zv = 1e7 if (lap_idx == 0 and idx == 0) else (idx * 2.5) % 100.0
            records_xz.append({
                'Time': t.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z',
                'x': xv,
                'z': zv,
                'Speed': 20.0,
                'Avg Track Wetness': 0.04,
            })
            time_vals.append((t - midnight).total_seconds())
            x_vals.append(xv)
            z_vals.append(zv)
            wet_vals.append(0.04)

    session_xz = _make_session_meta(
        track_name='PFI',
        class_name='iame_waterswift_restricted_cadet_uk',
        session_start_datetime=start_dt,
        has_seconds=True,
        kart_number='5',
        camera_projection={'vfov_deg': 50.0, 'resolution_px': [1920, 1080]},
    )
    with patch('upload_handlers.db.get_track', return_value=track_data):
        _, meta_rec, sum_rec = upload_handlers.process_telemetry_derivative_data(records_xz, session_xz, '/tmp')
        meta_col, sum_col = upload_handlers.process_telemetry_summary_from_columns(
            {
                'Time': np.array(time_vals, dtype=np.float64),
                'x': np.array(x_vals, dtype=np.float64),
                'z': np.array(z_vals, dtype=np.float64),
                'Avg Track Wetness': np.array(wet_vals, dtype=np.float64),
            },
            session_xz,
        )
    assert meta_col == meta_rec
    assert sum_col.equals(sum_rec)
    assert meta_col['track_conditions'] == 'Damp'

    # Case B: GPS-only 2 full laps + outlier + Wet condition
    records_gps: list[dict[str, Any]] = []
    gps_t: list[float] = []
    gps_lat: list[float] = []
    gps_lon: list[float] = []
    gps_wet: list[float] = []
    for lap_idx in range(2):
        for idx, pt in enumerate(cl[::5]):
            t = start_dt + datetime.timedelta(seconds=lap_idx * 68.5 + idx * 0.25)
            lat_v = 85.0 if (lap_idx == 0 and idx == 1) else float(pt['lat'])
            lon_v = 85.0 if (lap_idx == 0 and idx == 1) else float(pt['lon'])
            records_gps.append({
                'Time': t.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z',
                'Latitude': lat_v,
                'Longitude': lon_v,
                'Speed': 18.0,
                'Avg Track Wetness': 0.25,
            })
            gps_t.append((t - midnight).total_seconds())
            gps_lat.append(lat_v)
            gps_lon.append(lon_v)
            gps_wet.append(0.25)

    t_end = start_dt + datetime.timedelta(seconds=2 * 68.5)
    records_gps.append({
        'Time': t_end.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z',
        'Latitude': float(cl[0]['lat']),
        'Longitude': float(cl[0]['lon']),
        'Speed': 18.0,
        'Avg Track Wetness': 0.25,
    })
    gps_t.append((t_end - midnight).total_seconds())
    gps_lat.append(float(cl[0]['lat']))
    gps_lon.append(float(cl[0]['lon']))
    gps_wet.append(0.25)

    session_gps = _make_session_meta(
        driver_name='Driver B',
        track_name='PFI',
        league='club100',
        session_name='Heat 1',
        session_start_datetime=start_dt,
        has_seconds=True,
        origin=origin,
    )
    with patch('upload_handlers.db.get_track', return_value=track_data):
        _, meta_rec_g, sum_rec_g = upload_handlers.process_telemetry_derivative_data(records_gps, session_gps, '/tmp')
        meta_col_g, sum_col_g = upload_handlers.process_telemetry_summary_from_columns(
            {
                'Time': np.array(gps_t, dtype=np.float64),
                'Latitude': np.array(gps_lat, dtype=np.float64),
                'Longitude': np.array(gps_lon, dtype=np.float64),
                'Avg Track Wetness': np.array(gps_wet, dtype=np.float64),
            },
            session_gps,
        )
    assert meta_col_g == meta_rec_g
    assert sum_col_g.equals(sum_rec_g)
    assert meta_col_g['track_conditions'] == 'Wet'

    # Case C: Unknown acevo track raises NotFound
    session_unknown = _make_session_meta(
        track_name='Unknown Circuit',
        league='acevo',
        class_name='gt3',
        session_start_datetime=start_dt,
    )
    with patch('upload_handlers.db.get_track', return_value={}):
        with pytest.raises(NotFound):
            upload_handlers.process_telemetry_summary_from_columns(
                {'Time': np.array([1.0]), 'x': np.array([0.0]), 'z': np.array([0.0])},
                session_unknown,
            )

    # Case D: Non-monotonic Lap values without centerline match derivative_data
    nonmono_laps = [1, 2, 1, 2]
    nonmono_recs = [
        {
            'Time': (start_dt + datetime.timedelta(seconds=i * 10)).strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z',
            'Latitude': 54.123,
            'Longitude': -3.123,
            'Speed': 15.0,
            'Lap': nonmono_laps[i],
            'Lap Distance': float(i * 400),
        }
        for i in range(4)
    ]
    nonmono_cols = {
        'Time': np.array([(start_dt - midnight).total_seconds() + i * 10 for i in range(4)], dtype=np.float64),
        'Latitude': np.full(4, 54.123),
        'Longitude': np.full(4, -3.123),
        'Lap': np.array(nonmono_laps, dtype=np.float64),
        'Lap Distance': np.array([float(i * 400) for i in range(4)], dtype=np.float64),
    }
    with (patch('upload_handlers.db.get_track', return_value={}),
          patch('upload_handlers.is_lap_valid', return_value=True)):
        _, m_rec_nm, s_rec_nm = upload_handlers.process_telemetry_derivative_data(nonmono_recs, session_xz, '/tmp')
        m_col_nm, s_col_nm = upload_handlers.process_telemetry_summary_from_columns(nonmono_cols, session_xz)
    assert m_col_nm == m_rec_nm
    assert s_col_nm.equals(s_rec_nm)


# ---------------------------------------------------------------------------
# 4. HTTP Endpoint Integration Tests (/api/upload/files and /api/upload/stream)
# ---------------------------------------------------------------------------


def test_upload_endpoints_auth_and_acl() -> None:
    client = app.app.test_client()
    keys_full = _auth_keys(drivers=['Driver A'], leagues=['rotax'])
    keys_no_upload = {'no_upload_key': {'upload_sessions': None}}

    # 1. Missing and invalid key -> 401
    unauth_endpoints: list[tuple[str, dict[str, Any]]] = [
        ('/api/upload/stream', {'json': {}}),
        ('/api/upload/files', {'data': {}}),
    ]
    with patch('auth.load_keys', return_value=keys_full):
        for hdrs in [{}, {'X-API-Key': 'bad_key'}]:
            for path, kw in unauth_endpoints:
                resp = client.post(path, headers=hdrs, environ_base=_REMOTE, **kw)
                assert resp.status_code == 401
                assert resp.get_json() == {'error': 'Unauthorized: Invalid or missing API key.'}

    # 2. No upload permission -> 403
    with patch('auth.load_keys', return_value=keys_no_upload):
        for resp in [
            _post_stream(client, '', key='no_upload_key'),
            _post_files(client, {}, key='no_upload_key'),
        ]:
            assert resp.status_code == 403
            assert resp.get_json() == {'error': 'Forbidden: No session upload permission.'}

    # 3. Disallowed league / driver / overwrite existing driver -> 403
    with patch('auth.load_keys', return_value=keys_full):
        resp_lg_s = _post_stream(client, _make_csv(league='kartsim'))
        assert resp_lg_s.status_code == 403
        assert "Upload for league 'kartsim' is not permitted" in resp_lg_s.get_json()['error']

        resp_lg_f = _post_files(client, _make_files_payload({'league': 'kartsim'}))
        assert resp_lg_f.status_code == 403
        assert "Upload for league 'kartsim' is not permitted" in resp_lg_f.get_json()['error']

        resp_dr_s = _post_stream(client, _make_csv(league='rotax', driver_name='Driver B'))
        assert resp_dr_s.status_code == 403
        assert 'Forbidden: Upload for driver' in resp_dr_s.get_json()['error']

        resp_dr_f = _post_files(
            client,
            _make_files_payload(
                {'league': 'rotax'},
                results_csv='Pos,Positions Gained,No,Name,Laps,Time\n1,0,10,Driver B,5,5:00.000\n',
            ),
        )
        assert resp_dr_f.status_code == 403
        assert 'is not permitted' in resp_dr_f.get_json()['error']

        existing_df = pd.DataFrame([{'SessionID': '14_30_practice', 'Name': 'Driver B'}])
        with patch('race_db.RaceDB.load', return_value=existing_df):
            resp_ow_s = _post_stream(client, _make_csv(league='rotax'))
            assert resp_ow_s.status_code == 403
            assert "upload for driver 'Driver B'" in resp_ow_s.get_json()['error']

            resp_ow_f = _post_files(client, _make_files_payload({'league': 'rotax'}))
            assert resp_ow_f.status_code == 403
            assert "upload for driver 'Driver B'" in resp_ow_f.get_json()['error']


def test_files_upload_endpoint(tmp_path: Path) -> None:
    client = app.app.test_client()
    keys = _auth_keys()
    dummy_conn = _DummyConn(stale_ids=['2026_05_10_rowrah_14_01_practice'])

    with (
        patch('auth.load_keys', return_value=keys),
        patch.object(upload_handlers.db.__class__, 'conn', new_callable=PropertyMock, return_value=dummy_conn),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
        patch('upload_handlers.populate_db.populate_single_session', return_value='session_123') as mock_pop,
        patch('upload_handlers.invalidate_plot_cache') as mock_inv,
    ):
        # 1. Missing files, missing required metadata, invalid datetime -> 400
        resp_empty = _post_files(client, {})
        assert resp_empty.status_code == 400
        assert resp_empty.get_json() == {'error': 'Missing metadata or results files.'}

        resp_bad_meta = _post_files(client, _make_files_payload({'league': ''}))
        assert resp_bad_meta.status_code == 400
        assert 'Metadata missing required fields' in resp_bad_meta.get_json()['error']

        resp_bad_dt = _post_files(client, _make_files_payload({'session_start_datetime': 'bad-date'}))
        assert resp_bad_dt.status_code == 400
        assert resp_bad_dt.get_json()['error'] == session_time.INVALID_FORMAT_MESSAGE

        resp_bad_json = _post_files(
            client,
            {
                'metadata': (io.BytesIO(b'{not json'), 'metadata.json'),
                'results': (io.BytesIO(b'Name\nDriver A\n'), 'results.csv'),
            },
        )
        assert resp_bad_json.status_code == 400 and 'Invalid metadata JSON' in resp_bad_json.get_json()['error']

        resp_non_obj = _post_files(
            client,
            {
                'metadata': (io.BytesIO(b'[1, 2, 3]'), 'metadata.json'),
                'results': (io.BytesIO(b'Name\nDriver A\n'), 'results.csv'),
            },
        )
        assert resp_non_obj.status_code == 400 and 'must be an object' in resp_non_obj.get_json()['error']

        resp_bad_utf8 = _post_files(
            client,
            {
                'metadata': _make_files_payload()['metadata'],
                'results': (io.BytesIO(b'\xff\xfe'), 'results.csv'),
            },
        )
        assert resp_bad_utf8.status_code == 400 and 'Invalid UTF-8' in resp_bad_utf8.get_json()['error']

        for bad_meta in ({'league': '../../escape'}, {'class_name': '../../escape'}):
            resp_trav = _post_files(client, _make_files_payload(bad_meta))
            assert resp_trav.status_code == 400
        assert not (tmp_path.parent / 'escape').exists()

        # 2. Successful upload with penalties.csv, list class_name alias resolution, and legacy camera_projection
        resp_ok = _post_files(
            client,
            _make_files_payload(
                {
                    'class_name': ['KSP_IWC_RE_UK', 'cadet'],
                    'camera_vfov_deg': 55.0,
                    'camera_resolution_px': '2560x1440',
                },
                penalties_csv='No,Name,Penalty\n10,Driver A,5s\n',
            ),
        )
        assert resp_ok.status_code == 200
        assert resp_ok.get_json() == {
            'message': 'Files uploaded and session imported successfully.',
            'session_id': 'session_123',
        }
        mock_pop.assert_called_once()
        meeting_dir = tmp_path / 'kartsim' / 'iame_waterswift_restricted_cadet_uk' / '2026_05_10_rowrah'
        meta_path = meeting_dir / '14_30_practice_metadata.json'
        saved_meta = json.loads(meta_path.read_text(encoding='utf-8'))
        assert saved_meta['class_name'] == ['iame_waterswift_restricted_cadet_uk', 'cadet']
        assert saved_meta['camera_projection'] == {'vfov_deg': 55.0, 'resolution_px': [2560, 1440]}
        assert (meeting_dir / '14_30_practice_penalties.csv').exists()

        # 3. Overwrite omitting camera_projection retains it + supersedes stale AlphaTiming session
        stale_dir = tmp_path / 'kartsim' / 'cadet' / '2026_05_10_rowrah'
        stale_dir.mkdir(parents=True, exist_ok=True)
        old_csv = stale_dir / '14_01_practice.csv'
        old_meta = stale_dir / '14_01_practice_metadata.json'
        old_csv.write_text('old results', encoding='utf-8')
        old_meta.write_text(json.dumps({'session_name': 'Practice'}), encoding='utf-8')

        resp_ow1 = _post_files(
            client,
            _make_files_payload({
                'session_start_datetime': '2026-05-10 14:02',
                'camera_projection': {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]},
                'alphatiming_url': 'https://www.alpharacehub.com/club100/e/422748/s/878863/result',
            }),
        )
        assert resp_ow1.status_code == 200
        assert not old_csv.exists() and not old_meta.exists()
        assert '2026_05_10_rowrah_14_01_practice' in dummy_conn.deleted_sessions
        mock_inv.assert_any_call(['2026_05_10_rowrah_14_01_practice', '14_01_practice'])

        resp_ow2 = _post_files(
            client,
            _make_files_payload({'session_start_datetime': '2026-05-10 14:02'}),
        )
        assert resp_ow2.status_code == 200
        retained_meta = json.loads((stale_dir / '14_02_practice_metadata.json').read_text(encoding='utf-8'))
        assert retained_meta['camera_projection'] == {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}


def test_stream_upload_csv_flow_and_metadata_preservation(tmp_path: Path) -> None:
    client = app.app.test_client()
    keys = _auth_keys()

    csv_payload = _make_csv(
        [
            '2026-10-22T08:56:35.000Z,10.0,20.0,15.0,12.345,-1.200,0.500',
            '2026-10-22T08:56:35.100Z,12.0,22.0,16.0,14.500,-1.100,0.450',
        ],
        header='Time,x,z,Speed,Yaw Rate,Pitch Rate,Roll Rate',
        track_name='Monza',
        date='2026-10-22',
        time='08:56:35',
        league='acevo',
        class_name='Ferrari SF25',
        extra_meta={
            'Track configuration': 'GP',
            'Distance to rear axle': '1.5',
            'Track Origin Latitude': '45.61389',
            'Track Origin Longitude': '9.28624',
            'Track Origin Heading': '180.0',
        },
    )

    def _get_track(name: str) -> dict[str, Any] | None:
        return {'track_name': 'Monza GP Circuit'} if name == 'Monza GP' else None

    with (
        patch('auth.load_keys', return_value=keys),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
        patch('upload_handlers.db.get_track', side_effect=_get_track),
        patch('upload_handlers.populate_db.populate_single_session', return_value='session_acevo') as mock_pop,
    ):
        resp = _post_stream(client, gzip.compress(csv_payload.encode('utf-8')), headers={'Content-Encoding': 'gzip'})
        assert resp.status_code == 200
        assert resp.get_json() == {
            'message': 'Session completed and imported successfully.',
            'session_id': 'session_acevo',
        }
        mock_pop.assert_called_once()

        meeting_dir = tmp_path / 'acevo' / 'f1' / '2026_10_22_monza_gp_circuit'
        tel_dir = meeting_dir / 'telemetry'
        assert list(tel_dir.glob('*.csv')) == []
        stems = telemetry_store.list_driver_stems(str(tel_dir))
        assert len(stems) == 1

        exported = telemetry_store.export_session_csv(str(tel_dir), stems[0])
        assert exported is not None
        for expected_hdr in (
            'Track configuration,GP',
            'Distance to rear axle,1.5',
            'Track Origin Latitude,45.61389',
            'Track Origin Longitude,9.28624',
            'Track Origin Heading,180.0',
            '12.345',
            '-1.200',
        ):
            assert expected_hdr in exported

        lines = exported.splitlines()
        hdr_idx = next(i for i, ln in enumerate(lines) if 'Latitude' in ln and 'Longitude' in ln)
        cols = lines[hdr_idx].split(',')
        row0 = lines[hdr_idx + 1].split(',')
        assert row0[cols.index('Latitude')] != '' and row0[cols.index('Longitude')] != ''

        saved_meta = json.loads(next(meeting_dir.glob('*_metadata.json')).read_text(encoding='utf-8'))
        assert saved_meta['track_configuration'] == 'GP'
        assert saved_meta['distance_to_rear_axle'] == 1.5
        assert saved_meta['track_origin_lat'] == 45.61389

        # HTTP JSON error propagation: corrupt gzip & empty CSV (0 data rows -> cleans up .active)
        err_gz = _post_stream(client, b'bad_gzip', headers={'Content-Encoding': 'gzip'})
        assert err_gz.status_code == 400 and 'Decompression error' in err_gz.get_json()['error']

        empty_csv = _make_csv([], track_name='Rowrah', league='kartsim', class_name='cadet')
        err_empty = _post_stream(client, empty_csv)
        assert err_empty.status_code == 400
        assert 'No telemetry records found' in err_empty.get_json()['error']
        empty_active = (
            tmp_path / 'kartsim' / 'cadet' / '2026_05_10_rowrah'
            / 'telemetry' / '14_30_practice_driver_a.active'
        )
        assert not empty_active.exists()

        # Path traversal via League or Class -> 400 without creating directories
        assert _post_stream(client, _make_csv(league='../../escape')).status_code == 400
        assert _post_stream(client, _make_csv(class_name='../../escape')).status_code == 400
        assert not (tmp_path.parent / 'escape').exists()


def test_stream_upload_pruning_and_merging(tmp_path: Path) -> None:
    client = app.app.test_client()
    keys = _auth_keys()

    telemetry_dir = tmp_path / 'kartsim' / 'cadet' / '2026_05_10_rowrah' / 'telemetry'
    telemetry_dir.mkdir(parents=True, exist_ok=True)
    pre_existing_csv = (
        'Format,RaceTools CSV\n'
        'Track name,Rowrah\n'
        'Date,2026-05-10\n'
        'Time,14:30:00\n'
        'Driver name,Driver A\n'
        'League,kartsim\n'
        'Class,cadet\n'
        'Session,Practice\n'
        '\n'
        'Record,Time,Latitude,Longitude,Speed (m/s),GForceLat,GForceLon,'
        'GForceVert,Throttle,Brake,Steering Wheel Angle (deg),Lap\n'
        '1,2026-05-10T14:30:00.000Z,54.123,-3.123,10.0,0.1,0.2,0.3,50.0,0.0,10.0,1\n'
        '2,2026-05-10T14:30:01.000Z,54.124,-3.124,11.0,0.1,0.2,0.3,60.0,0.0,12.0,1\n'
        '3,2026-05-10T14:30:02.000Z,54.125,-3.125,12.0,0.1,0.2,0.3,70.0,0.0,14.0,1\n'
    )
    (telemetry_dir / '14_30_practice_driver_a.csv').write_text(pre_existing_csv, encoding='utf-8')

    new_upload_csv = _make_csv([
        '2026-05-10T14:30:01.500Z,54.1245,-3.1245,11.5,1',
        '2026-05-10T14:30:02.500Z,54.1255,-3.1255,12.5,1',
    ])

    with (
        patch('auth.load_keys', return_value=keys),
        patch('upload_handlers.db.get_track', return_value={}),
        patch('upload_handlers.populate_db.populate_single_session', return_value='session_merged_123'),
    ):
        response = _post_stream(client, new_upload_csv)
        assert response.status_code == 200

    active_prim = telemetry_dir / '14_30_practice_driver_a.active' / '_primary'
    assert active_prim.is_dir() and any(p.suffix == '.brt1' for p in active_prim.iterdir())

    exported = telemetry_store.export_session_csv(str(telemetry_dir), '14_30_practice_driver_a', track_data={})
    assert exported is not None
    lines = exported.splitlines()
    blank_idx = next(i for i, ln in enumerate(lines) if not ln.strip())
    records = list(csv.DictReader(lines[blank_idx + 1:]))
    assert [r['Time'] for r in records] == [
        '2026-05-10T14:30:00.000Z',
        '2026-05-10T14:30:01.000Z',
        '2026-05-10T14:30:01.500Z',
        '2026-05-10T14:30:02.500Z',
    ]


def test_stream_upload_preserves_alphatiming_session(tmp_path: Path) -> None:
    """Verify streaming telemetry for a session with AlphaTiming data preserves official metadata/summary/DB."""
    client = app.app.test_client()
    keys = _auth_keys(see_telemetry=False)

    meeting_dir = tmp_path / 'club100' / 'cadet' / '2026_05_10_rowrah'
    meeting_dir.mkdir(parents=True, exist_ok=True)
    meta_path = meeting_dir / '14_30_practice_metadata.json'
    summary_path = meeting_dir / '14_30_practice.csv'

    official_meta = {
        'alphatiming_url': 'https://results.alphatiming.co.uk/club100/e/123/s/456/result',
        'session_start_datetime': '2026-05-10 14:30',
        'track_name': 'Rowrah',
        'league': 'club100',
        'class_name': 'cadet',
        'session_name': 'Practice',
    }
    meta_path.write_text(json.dumps(official_meta, indent=4), encoding='utf-8')

    official_summary_csv = (
        'Pos,Positions Gained,No,Name,Laps,Time,Gap,Best,On,Lap 1,Lap 2\n'
        '1,0,10,Driver B,2,2:00.000,,1:00.000,1,1:00.000,1:00.000\n'
        '2,0,12,Driver A,2,2:00.000,0.000,1:00.000,1,1:00.000,1:00.000\n'
    )
    summary_path.write_text(official_summary_csv, encoding='utf-8')

    with (
        patch('auth.load_keys', return_value=keys),
        patch('upload_handlers.db.get_track', return_value={}),
        patch('upload_handlers.populate_db.populate_single_session') as mock_populate,
    ):
        response = _post_stream(client, _make_csv(league='club100'))
        assert response.status_code == 200
        assert response.get_json()['session_id'] == '2026_05_10_rowrah_14_30_practice'
        mock_populate.assert_not_called()

    assert json.loads(meta_path.read_text(encoding='utf-8'))['alphatiming_url'] == official_meta['alphatiming_url']
    assert summary_path.read_text(encoding='utf-8') == official_summary_csv

    telemetry_dir = meeting_dir / 'telemetry'
    assert list(telemetry_dir.glob('*.csv')) == []
    assert '14_30_practice_driver_a' in telemetry_store.list_driver_stems(str(telemetry_dir))


def test_stream_upload_multi_driver_session(tmp_path: Path) -> None:
    client = app.app.test_client()
    keys = _auth_keys(drivers=['*'], see_telemetry=False)
    meeting_dir = tmp_path / 'kartsim' / 'cadet' / '2026_05_10_rowrah'

    driver_a_csv = _make_csv([
        '2026-05-10T14:30:00.000Z,54.123,-3.123,10.0,1',
        '2026-05-10T14:30:55.000Z,54.123,-3.123,10.0,1',
    ], driver_name='Driver A')
    driver_b_csv = _make_csv([
        '2026-05-10T14:30:00.000Z,54.123,-3.123,10.0,1',
        '2026-05-10T14:30:52.000Z,54.123,-3.123,10.0,1',
    ], driver_name='Driver B')

    with (
        patch('auth.load_keys', return_value=keys),
        patch('upload_handlers.db.get_track', return_value={}),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
        patch(
            'upload_handlers.populate_db.populate_single_session',
            return_value='2026_05_10_rowrah_14_30_practice',
        ),
    ):
        assert _post_stream(client, driver_a_csv).status_code == 200
        assert _post_stream(client, driver_b_csv).status_code == 200

    telemetry_dir = meeting_dir / 'telemetry'
    assert set(telemetry_store.list_driver_stems(str(telemetry_dir))) == {
        '14_30_practice_driver_a',
        '14_30_practice_driver_b',
    }
    assert list(telemetry_dir.glob('*.csv')) == []

    df_summary = pd.read_csv(meeting_dir / '14_30_practice.csv')
    assert len(df_summary) == 2
    assert set(df_summary['Name']) == {'Driver A', 'Driver B'}
    assert set(df_summary['Pos']) == {1, 2}


def test_stream_upload_brt1_flow_nan_keyframes_and_multi_row_deltas(tmp_path: Path) -> None:
    client = app.app.test_client()
    keys = _auth_keys(leagues=['kartsim'])

    meta = {
        'Track name': 'Rowrah',
        'Date': '2026-05-10',
        'Time': '14:30:00',
        'Driver name': 'Driver A',
        'League': 'kartsim',
        'Class': 'cadet',
        'Session': 'Practice',
        'Session ID': 'practice_brt1',
    }
    channels = [
        {'name': 'Time', 'scale': 0.001},
        {'name': 'Latitude', 'scale': 1e-7},
        {'name': 'Longitude', 'scale': 1e-7},
        {'name': 'Speed', 'scale': 0.01},
        {'name': 'Lap', 'scale': 1.0},
    ]

    # Build stream exercising: 0x03 baseline -> single-row 0x04 with Speed=NaN -> 0x03 keyframe
    # -> multi-row 0x04 with Speed=NaN mid-chunk -> 0x03 keyframe -> multi-row 0x04 valid -> 0xFF EOS
    buf = bytearray()
    buf.extend(telemetry_store.pack_brt1_chunk(0x01, b'BRT1'))
    buf.extend(telemetry_store.pack_brt1_chunk(
        0x02, json.dumps({'metadata': meta, 'channels': channels}).encode('utf-8')
    ))
    buf.extend(telemetry_store.pack_brt1_chunk(0x03, struct.pack('<5d', 0.0, 54.123, -3.123, 10.0, 1.0)))
    buf.extend(telemetry_store.pack_brt1_chunk(0x04, struct.pack('<5h', 10, 50, -50, -32768, 0)))
    buf.extend(telemetry_store.pack_brt1_chunk(0x03, struct.pack('<5d', 0.02, 54.124, -3.124, 10.5, 1.0)))
    # Multi-row 0x04 chunk (3 rows): row 0 valid, row 1 Speed=NaN, row 2 keeps NaN
    mr_nan = (
        struct.pack('<5h', 10, 100, -100, 10, 0)
        + struct.pack('<5h', 10, 50, -50, -32768, 0)
        + struct.pack('<5h', 10, 50, -50, 0, 0)
    )
    buf.extend(telemetry_store.pack_brt1_chunk(0x04, mr_nan))
    # Keyframe recovery + valid multi-row 0x04 chunk (2 rows) + EOS
    buf.extend(telemetry_store.pack_brt1_chunk(0x03, struct.pack('<5d', 0.06, 54.125, -3.125, 11.0, 1.0)))
    mr_ok = struct.pack('<5h', 10, 50, -50, 15, 0) + struct.pack('<5h', 10, 50, -50, 15, 0)
    buf.extend(telemetry_store.pack_brt1_chunk(0x04, mr_ok))
    buf.extend(telemetry_store.pack_brt1_chunk(0xFF, b''))

    with (
        patch('auth.load_keys', return_value=keys),
        patch('upload_handlers.db.get_track', return_value={}),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
        patch('upload_handlers.populate_db.populate_single_session', return_value='session_brt1_123') as mock_pop,
    ):
        resp = _post_stream(
            client,
            brotli.compress(bytes(buf)),
            headers={'Content-Type': 'application/octet-stream', 'Content-Encoding': 'br'},
        )
        assert resp.status_code == 200
        assert resp.get_json() == {
            'message': 'Session completed and imported successfully.',
            'session_id': 'session_brt1_123',
        }
        mock_pop.assert_called_once()

        tel_dir = tmp_path / 'kartsim' / 'cadet' / '2026_05_10_rowrah' / 'telemetry'
        cols, _, _ = telemetry_store.read_driver_columns(
            str(tel_dir), 'practice_brt1_driver_a', requested_channels=['Time', 'Latitude', 'Speed']
        )
        assert len(cols['Time']) == 9
        assert np.isnan(cols['Speed'][1])
        assert cols['Speed'][2] == pytest.approx(10.5, abs=1e-2)
        assert cols['Speed'][3] == pytest.approx(10.6, abs=1e-2)
        assert np.isnan(cols['Speed'][4]) and np.isnan(cols['Speed'][5])
        assert cols['Latitude'][6] == pytest.approx(54.125, abs=1e-6)
        assert cols['Speed'][6] == pytest.approx(11.0, abs=1e-2)
        assert cols['Speed'][8] == pytest.approx(11.3, abs=1e-2)

        # Empty BRT1 (0 samples) -> 400 and .active cleaned up
        empty_meta = dict(meta, **{'Session ID': 'empty_brt1'})
        empty_brt1 = _make_brt1_stream(empty_meta, channels, [], eos=True)
        resp_empty = _post_stream(client, empty_brt1, headers={'Content-Type': 'application/octet-stream'})
        assert resp_empty.status_code == 400
        assert 'No telemetry records found' in resp_empty.get_json()['error']
        assert not (tel_dir / 'empty_brt1_driver_a.active').exists()

        # Error cases: truncated header, unknown chunk type, forbidden driver
        assert _post_stream(client, b'\x04\x00').status_code == 400
        magic_meta = (
            telemetry_store.pack_brt1_chunk(0x01, b'BRT1')
            + telemetry_store.pack_brt1_chunk(
                0x02, json.dumps({'metadata': meta, 'channels': channels}).encode('utf-8')
            )
            + b'\x02\x00\x77\x00\x00'
        )
        resp_unk = _post_stream(client, magic_meta)
        assert resp_unk.status_code == 400 and 'Unknown BRT1 chunk type' in resp_unk.get_json()['error']

        forbidden_bytes = _make_brt1_stream(
            dict(meta, **{'Driver name': 'Forbidden Driver'}),
            channels,
            [{'Time': 0.0, 'Latitude': 54.0, 'Longitude': -3.0, 'Speed': 10.0, 'Lap': 1}],
        )
        resp_forb = _post_stream(client, forbidden_bytes)
        assert resp_forb.status_code == 403 and 'Forbidden: Upload for driver' in resp_forb.get_json()['error']


def test_stream_upload_mid_stream_live_flush_and_readable_brtc(tmp_path: Path) -> None:
    """Verify active BRT1 streaming flushes mid-stream and stays readable via ensure_readable_brtc."""
    client = app.app.test_client()
    keys = _auth_keys(leagues=['kartsim'])
    meta = {
        'Track name': 'Rowrah',
        'Date': '2026-05-10',
        'Time': '14:30:00',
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
    ]

    records_part1 = [
        {'Time': round(i * 0.01, 3), 'x': float(i), 'z': float(i) * 0.5, 'Speed': 15.0 + (i % 5)}
        for i in range(300)
    ]
    records_part2 = [
        {'Time': round(i * 0.01, 3), 'x': float(i), 'z': float(i) * 0.5, 'Speed': 16.0}
        for i in range(300, 400)
    ]

    full_bytes = _make_brt1_stream(meta, channels, records_part1 + records_part2, eos=True)
    split_pos = len(_make_brt1_stream(meta, channels, records_part1))
    part1, part2 = full_bytes[:split_pos], full_bytes[split_pos:]

    meeting_dir = tmp_path / 'kartsim' / 'cadet' / '2026_05_10_rowrah'
    tel_dir = meeting_dir / 'telemetry'
    stem = '14_30_practice_driver_a'
    observed_mid_stream: dict[str, Any] = {}

    class _TwoStageStream:
        def __init__(self, first: bytes, second: bytes, on_mid_read: Any) -> None:
            self._parts = [first, second]
            self._idx = 0
            self._cursor = 0
            self._total_len = len(first) + len(second)
            self._on_mid_read = on_mid_read

        def tell(self) -> int:
            return self._cursor

        def seek(self, offset: int, whence: int = 0) -> int:
            if whence == 2:
                self._cursor = self._total_len + offset
            elif whence == 1:
                self._cursor += offset
            else:
                self._cursor = offset
            return self._cursor

        def read(self, _size: int = -1) -> bytes:
            if self._idx == 1:
                self._on_mid_read()
            if self._idx < len(self._parts):
                chunk = self._parts[self._idx]
                self._idx += 1
                self._cursor += len(chunk)
                return chunk
            return b''

    with (
        patch('auth.load_keys', return_value=keys),
        patch('upload_handlers.STREAM_FLUSH_INTERVAL_SEC', 0.0),
        patch('upload_handlers.db.get_track', return_value={}),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
        patch(
            'upload_handlers.populate_db.populate_single_session',
            return_value='2026_05_10_rowrah_14_30_practice',
        ) as mock_populate,
    ):
        def _inspect_mid_stream() -> None:
            observed_mid_stream['populate_calls'] = mock_populate.call_count
            observed_mid_stream['meta_exists'] = (meeting_dir / '14_30_practice_metadata.json').exists()
            observed_mid_stream['summary_exists'] = (meeting_dir / '14_30_practice.csv').exists()
            pair = telemetry_store.ensure_readable_brtc(str(tel_dir), stem, track_info={})
            observed_mid_stream['pair'] = pair
            if pair is not None:
                observed_mid_stream['mid_rows'] = telemetry_brtc.read_brtc_manifest(pair[0]).get('row_count')

        resp = _post_stream(
            client,
            headers={'Content-Type': 'application/octet-stream'},
            input_stream=_TwoStageStream(part1, part2, _inspect_mid_stream),
        )
        assert resp.status_code == 200

    assert observed_mid_stream['populate_calls'] >= 1
    assert observed_mid_stream['meta_exists'] is True
    assert observed_mid_stream['summary_exists'] is True
    assert observed_mid_stream['pair'] is not None
    assert 256 <= observed_mid_stream['mid_rows'] <= 300

    cols_final, _, _ = telemetry_store.read_driver_columns(str(tel_dir), stem, requested_channels=['Time', 'Speed'])
    assert len(cols_final['Time']) == 400
    assert cols_final['Speed'][350] == pytest.approx(16.0, abs=0.05)


def test_brt1_large_68_channel_upload_with_preexisting_and_abort_cleanup(tmp_path: Path) -> None:
    """Verify 68-channel compressed BRT1 upload, preexisting pruning, and abort keep/cleanup."""
    client = app.app.test_client()
    keys = _auth_keys(leagues=['kartsim'])
    meeting_dir = tmp_path / 'kartsim' / 'cadet' / '2026_05_10_rowrah'
    tel_dir = meeting_dir / 'telemetry'
    tel_dir.mkdir(parents=True)
    stem = '14_30_practice_driver_a'

    ch_names = ['Time', 'x', 'z', 'Speed', 'Avg Track Wetness'] + [f'AuxCh{i}' for i in range(63)]
    ch_scales = [0.001, 0.01, 0.01, 0.01, 0.001] + [0.01] * 63
    m = len(ch_names)

    n_pre = 1000
    pre_cols: dict[str, np.ndarray] = {
        'Time': np.array([52200.0 + i * 0.01 for i in range(n_pre)], dtype=np.float64),
        'x': np.linspace(0.0, 50.0, n_pre, dtype=np.float64),
        'z': np.linspace(0.0, 25.0, n_pre, dtype=np.float64),
        'Speed': np.full(n_pre, 15.0, dtype=np.float64),
        'Avg Track Wetness': np.zeros(n_pre, dtype=np.float64),
    }
    for i in range(63):
        pre_cols[f'AuxCh{i}'] = np.full(n_pre, float(i), dtype=np.float64)

    telemetry_brtc.write_brtc(
        telemetry_store.primary_brtc_path(str(tel_dir), stem),
        columns=pre_cols,
        metadata={
            'driver_name': 'Driver A',
            'track_name': 'Rowrah',
            'league': 'kartsim',
            'class_name': 'cadet',
            'session_name': 'Practice',
            'session_start_date': '2026-05-10',
            'session_start_time': '14:30:00',
        },
        column_order=ch_names,
    )

    n_new = 20000
    meta = {
        'Track name': 'Rowrah',
        'Date': '2026-05-10',
        'Time': '14:30:00',
        'Driver name': 'Driver A',
        'League': 'kartsim',
        'Class': 'cadet',
        'Session': 'Practice',
    }
    channels_spec = [{'name': nm, 'scale': sc} for nm, sc in zip(ch_names, ch_scales)]
    raw_stream = bytearray()
    raw_stream.extend(telemetry_store.pack_brt1_chunk(0x01, b'BRT1'))
    raw_stream.extend(telemetry_store.pack_brt1_chunk(
        0x02, json.dumps({'metadata': meta, 'channels': channels_spec}).encode('utf-8')
    ))
    base_row = [5.0, 25.0, 12.5, 20.0, 0.0] + [float(i) for i in range(63)]
    raw_stream.extend(telemetry_store.pack_brt1_chunk(0x03, struct.pack(f'<{m}d', *base_row)))

    delta_bytes = struct.pack(f'<{m}h', *([10, 1, 1, 0, 0] + [0] * 63))
    single_chunk = telemetry_store.pack_brt1_chunk(0x04, delta_bytes)
    raw_stream.extend(single_chunk * (n_new - 1))
    raw_stream.extend(telemetry_store.pack_brt1_chunk(0xFF, b''))
    compressed_stream = brotli.compress(bytes(raw_stream), quality=4)

    with (
        patch('auth.load_keys', return_value=keys),
        patch('upload_handlers.db.get_track', return_value={}),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
        patch(
            'upload_handlers.populate_db.populate_single_session',
            return_value='2026_05_10_rowrah_14_30_practice',
        ),
    ):
        resp = _post_stream(
            client,
            compressed_stream,
            headers={'Content-Type': 'application/octet-stream', 'Content-Encoding': 'br'},
        )
        assert resp.status_code == 200

    merged_cols, _, _ = telemetry_store.read_driver_columns(
        str(tel_dir), stem, requested_channels=['Time', 'Speed']
    )
    assert len(merged_cols['Time']) == 20500
    assert merged_cols['Time'][0] == pytest.approx(52200.0, abs=1e-3)
    assert merged_cols['Time'][499] == pytest.approx(52204.99, abs=1e-3)
    assert merged_cols['Time'][500] == pytest.approx(52205.00, abs=1e-3)
    assert merged_cols['Speed'][500] == pytest.approx(20.0, abs=1e-2)

    # Part 2: Aborted stream after valid chunks keeps partial segment
    abort_stem = '15_00_practice_driver_a'
    abort_meta = dict(meta, Time='15:00:00')
    partial_raw = bytearray()
    partial_raw.extend(telemetry_store.pack_brt1_chunk(0x01, b'BRT1'))
    partial_raw.extend(telemetry_store.pack_brt1_chunk(
        0x02, json.dumps({'metadata': abort_meta, 'channels': channels_spec}).encode('utf-8')
    ))
    partial_raw.extend(telemetry_store.pack_brt1_chunk(0x03, struct.pack(f'<{m}d', *base_row)))
    partial_raw.extend(single_chunk * 5)
    partial_raw.extend(b'\x20\x00\x04\x01\x02')

    with (
        patch('auth.load_keys', return_value=keys),
        patch('upload_handlers.db.get_track', return_value={}),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
        patch(
            'upload_handlers.populate_db.populate_single_session',
            return_value='2026_05_10_rowrah_15_00_practice',
        ),
    ):
        resp_abort = _post_stream(
            client, bytes(partial_raw), headers={'Content-Type': 'application/octet-stream'}
        )
        assert resp_abort.status_code == 400

    segs_kept = list((tel_dir / f'{abort_stem}.active' / '_primary').glob('*.brt1'))
    assert len(segs_kept) == 1
    assert upload_handlers._segment_has_any_samples(str(segs_kept[0])) is True

    # Part 3: Aborted stream with 0 valid samples cleans up segment and empty .active dir
    empty_stem = '16_00_practice_driver_a'
    empty_meta = dict(meta, Time='16:00:00')
    empty_abort = bytearray()
    empty_abort.extend(telemetry_store.pack_brt1_chunk(0x01, b'BRT1'))
    empty_abort.extend(telemetry_store.pack_brt1_chunk(
        0x02, json.dumps({'metadata': empty_meta, 'channels': channels_spec}).encode('utf-8')
    ))
    empty_abort.extend(b'\x02\x00\x77\x00\x00')

    with (
        patch('auth.load_keys', return_value=keys),
        patch('upload_handlers.db.get_track', return_value={}),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
    ):
        resp_empty = _post_stream(
            client, bytes(empty_abort), headers={'Content-Type': 'application/octet-stream'}
        )
        assert resp_empty.status_code == 400

    assert not (tel_dir / f'{empty_stem}.active').exists()


# ---------------------------------------------------------------------------
# 5. Native Track Matcher / Viterbi Tests
# ---------------------------------------------------------------------------


def test_interpolate_lap_distances() -> None:
    centerline = [
        {'lat': 0.0, 'lon': 0.0, 'dist': 0.0},
        {'lat': 0.0, 'lon': 0.1, 'dist': 10.0},
        {'lat': 0.1, 'lon': 0.1, 'dist': 20.0},
        {'lat': 0.1, 'lon': 0.0, 'dist': 30.0},
    ]
    dists = upload_handlers.interpolate_lap_distances(
        np.array([0.0, 0.0, 0.0]),
        np.array([0.025, 0.05, 0.075]),
        np.array([1, 1, 1]),
        centerline,
        40.0,
    )
    np.testing.assert_allclose(dists, [2.5, 5.0, 7.5], rtol=1e-5)


def _meters_loop_to_centerline(
    waypoints_xy: list[tuple[float, float]],
    step_m: float = 2.0,
    close_gap_m: float = 0.0,
    lat0: float = 53.0,
    lon0: float = -0.66,
) -> tuple[list[dict[str, float]], float]:
    """Build a dense GPS centerline dict list and total lap_length from meter waypoints."""
    m_lat = 111320.0
    m_lon = 111320.0 * math.cos(math.radians(lat0))
    pts_xy: list[tuple[float, float]] = []
    dists: list[float] = []
    acc = 0.0
    n_wp = len(waypoints_xy)
    for idx in range(n_wp):
        ax, ay = waypoints_xy[idx]
        bx, by = waypoints_xy[(idx + 1) % n_wp]
        seg_len = math.hypot(bx - ax, by - ay)
        n_steps = max(1, int(round(seg_len / step_m)))
        for s in range(n_steps):
            frac = s / n_steps
            px = ax + frac * (bx - ax)
            py = ay + frac * (by - ay)
            if idx == n_wp - 1 and close_gap_m > 0.0 and (1.0 - frac) * seg_len < close_gap_m:
                continue
            pts_xy.append((px, py))
            dists.append(acc + frac * seg_len)
        acc += seg_len

    cl = [
        {
            'lat': lat0 + py / m_lat,
            'lon': lon0 + px / m_lon,
            'dist': d,
        }
        for (px, py), d in zip(pts_xy, dists)
    ]
    return cl, acc


def test_viterbi_bridge_self_intersection_and_edge_cases() -> None:
    """Verify Viterbi track matching handles bridges, starting on bridge, reverse driving, NaNs, and S/F jitter."""
    lat0, lon0 = 53.0, -0.66
    m_lat = 111320.0
    m_lon = 111320.0 * math.cos(math.radians(lat0))

    # 1. Orthogonal figure-8 bridge where branches at (0, 0) are at dist ~60 m and ~980 m (> 0.5 * lap_length)
    waypoints = [
        (-60.0, 0.0),
        (260.0, 0.0),
        (260.0, -200.0),
        (0.0, -200.0),
        (0.0, 60.0),
        (-60.0, 60.0),
    ]
    cl, lap_len = _meters_loop_to_centerline(waypoints, step_m=2.0, lat0=lat0, lon0=lon0)
    cl_lat = np.array([p['lat'] for p in cl], dtype=np.float64)
    cl_lon = np.array([p['lon'] for p in cl], dtype=np.float64)
    cl_dist = np.array([p['dist'] for p in cl], dtype=np.float64)

    lap_pts_xy: list[tuple[float, float]] = []
    for idx in range(len(waypoints)):
        ax, ay = waypoints[idx]
        bx, by = waypoints[(idx + 1) % len(waypoints)]
        seg_len = math.hypot(bx - ax, by - ay)
        n_steps = max(1, int(round(seg_len / 2.5)))
        for s in range(n_steps):
            frac = s / n_steps
            px = ax + frac * (bx - ax)
            py = ay + frac * (by - ay)
            if idx == 0 and -40.0 <= px <= 40.0:
                py -= 1.5
            elif idx == 3 and -40.0 <= py <= 40.0:
                px += 1.5
            lap_pts_xy.append((px, py))

    two_laps_xy = lap_pts_xy + lap_pts_xy
    drv_lat = np.array([lat0 + py / m_lat for _, py in two_laps_xy], dtype=np.float64)
    drv_lon = np.array([lon0 + px / m_lon for px, _ in two_laps_xy], dtype=np.float64)

    laps, dists = _telemetry_native.match_track_laps_and_distances(
        drv_lat, drv_lon, cl_lat, cl_lon, cl_dist, lap_len
    )
    assert list(np.unique(laps)) == [1, 2]
    for lnum in (1, 2):
        d_lap = dists[laps == lnum]
        assert np.all(np.abs(np.diff(d_lap)) < 10.0), f'Unexpected jump on lap {lnum}'

    assert np.array_equal(
        laps, _telemetry_native.detect_lap_crossings(drv_lat, drv_lon, cl_lat, cl_lon, cl_dist, lap_len)
    )
    assert np.allclose(
        dists,
        _telemetry_native.interpolate_lap_distances(drv_lat, drv_lon, laps, cl_lat, cl_lon, cl_dist, lap_len),
    )

    # 2. Starting directly ON the bridge
    start_on_bridge_xy = [(float(x), -1.5) for x in np.arange(0.0, 120.0, 2.0)]
    sob_lat = np.array([lat0 + py / m_lat for _, py in start_on_bridge_xy], dtype=np.float64)
    sob_lon = np.array([lon0 + px / m_lon for px, _ in start_on_bridge_xy], dtype=np.float64)
    sob_laps, sob_dists = _telemetry_native.match_track_laps_and_distances(
        sob_lat, sob_lon, cl_lat, cl_lon, cl_dist, lap_len
    )
    assert np.all(sob_laps == 1)
    assert 55.0 <= sob_dists[0] <= 65.0
    assert np.all(np.diff(sob_dists) > 0.0)

    # 3. Driving backwards across the bridge
    rev_xy = [(float(x), -1.5) for x in np.arange(50.0, -55.0, -2.0)]
    rev_lat = np.array([lat0 + py / m_lat for _, py in rev_xy], dtype=np.float64)
    rev_lon = np.array([lon0 + px / m_lon for px, _ in rev_xy], dtype=np.float64)
    _, rev_dists = _telemetry_native.match_track_laps_and_distances(
        rev_lat, rev_lon, cl_lat, cl_lon, cl_dist, lap_len
    )
    assert np.all(rev_dists < 200.0)
    assert np.all(np.abs(np.diff(rev_dists)) < 10.0)

    # 4. Single-sample NaN gap right on the bridge + genuine mid-session teleport
    gap_lat = drv_lat[:len(lap_pts_xy)].copy()
    gap_lon = drv_lon[:len(lap_pts_xy)].copy()
    bridge_idx = 24
    gap_lat[bridge_idx] = np.nan
    gap_lon[bridge_idx] = np.nan
    tele_pts = [(0.0, float(y)) for y in np.linspace(-50.0, -10.0, 20)]
    gap_lat[-20:] = np.array([lat0 + py / m_lat for _, py in tele_pts])
    gap_lon[-20:] = np.array([lon0 + px / m_lon for px, _ in tele_pts])
    _, gap_dists = _telemetry_native.match_track_laps_and_distances(
        gap_lat, gap_lon, cl_lat, cl_lon, cl_dist, lap_len
    )
    assert np.isnan(gap_dists[bridge_idx])
    assert abs(gap_dists[bridge_idx + 1] - gap_dists[bridge_idx - 1]) < 10.0
    assert 920.0 <= gap_dists[-1] <= 980.0

    # 5. Parallel overpass (~1.2 m apart) where driver is closer to wrong parallel branch
    par_wp = [
        (0.0, 0.0), (100.0, 0.0), (100.0, 80.0), (0.0, 80.0),
        (0.0, 1.2), (100.0, 1.2), (100.0, -80.0), (0.0, -80.0),
    ]
    pcl, plap_len = _meters_loop_to_centerline(par_wp, step_m=2.0, lat0=lat0, lon0=lon0)
    pcl_lat = np.array([p['lat'] for p in pcl], dtype=np.float64)
    pcl_lon = np.array([p['lon'] for p in pcl], dtype=np.float64)
    pcl_dist = np.array([p['dist'] for p in pcl], dtype=np.float64)
    p_xy = [(float(x), 0.8 if 20.0 <= x <= 80.0 else 0.0) for x in np.arange(0.0, 100.0, 2.0)]
    p_lat = np.array([lat0 + py / m_lat for _, py in p_xy], dtype=np.float64)
    p_lon = np.array([lon0 + px / m_lon for px, _ in p_xy], dtype=np.float64)
    _, p_dists = _telemetry_native.match_track_laps_and_distances(
        p_lat, p_lon, pcl_lat, pcl_lon, pcl_dist, plap_len
    )
    assert np.all(p_dists <= 105.0)
    assert np.all(np.abs(np.diff(p_dists)) < 10.0)


def test_viterbi_open_loop_sf_wobble_shortcut_and_real_pfi_bridge() -> None:
    """Verify open-loop S/F closing, S/F jitter wobble, mid-lap shortcut + S/F, and real PFI Litchfield Bridge."""
    lat0, lon0 = 53.0, -0.66
    m_lat = 111320.0
    m_lon = 111320.0 * math.cos(math.radians(lat0))

    sq_wp = [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)]
    cl, lap_len = _meters_loop_to_centerline(sq_wp, step_m=2.0, close_gap_m=4.0, lat0=lat0, lon0=lon0)
    assert cl[-1]['dist'] < lap_len - 2.0
    cl_lat = np.array([p['lat'] for p in cl], dtype=np.float64)
    cl_lon = np.array([p['lon'] for p in cl], dtype=np.float64)
    cl_dist = np.array([p['dist'] for p in cl], dtype=np.float64)

    pts_xy = [
        (0.0, 0.2),
        (0.2, 0.0),
        (0.0, 0.2),
        (0.3, 0.0),
    ]
    pts_xy.extend([(float(x), 0.0) for x in np.arange(4.0, 62.0, 4.0)])
    pts_xy.extend([(0.0, float(y)) for y in np.arange(80.0, 0.0, -4.0)])
    pts_xy.extend([(float(x), 0.0) for x in np.arange(0.0, 44.0, 4.0)])

    d_lat = np.array([lat0 + py / m_lat for _, py in pts_xy], dtype=np.float64)
    d_lon = np.array([lon0 + px / m_lon for px, _ in pts_xy], dtype=np.float64)
    laps, dists = _telemetry_native.match_track_laps_and_distances(
        d_lat, d_lon, cl_lat, cl_lon, cl_dist, lap_len
    )
    assert list(np.unique(laps)) == [1, 2, 3]
    assert laps[0] == 1
    assert np.all(laps[1:39] == 2)
    assert np.all(laps[39:] == 3)
    assert dists[38] == pytest.approx(396.0, abs=0.5)
    assert dists[39] == pytest.approx(0.0, abs=0.1)
    assert dists[-1] == pytest.approx(40.0, abs=0.5)

    track_data = db.get_track('PFI')
    assert track_data is not None and track_data.get('center_line')
    pfi_cl = track_data['center_line']
    pfi_lat = np.array([p['lat'] for p in pfi_cl], dtype=np.float64)
    pfi_lon = np.array([p['lon'] for p in pfi_cl], dtype=np.float64)
    pfi_dist = np.array([p['dist'] for p in pfi_cl], dtype=np.float64)
    pfi_len = float(track_data['lap_length'])

    sub_lat = pfi_lat[::3]
    sub_lon = pfi_lon[::3]
    sub_dist = pfi_dist[::3]
    offset_lat = sub_lat.copy()
    bridge_mask = ((sub_dist >= 140.0) & (sub_dist <= 165.0)) | ((sub_dist >= 340.0) & (sub_dist <= 365.0))
    offset_lat[bridge_mask] += 1.5 / m_lat

    two_lat = np.concatenate([offset_lat, offset_lat])
    two_lon = np.concatenate([sub_lon, sub_lon])
    pfi_laps, pfi_dists = _telemetry_native.match_track_laps_and_distances(
        two_lat, two_lon, pfi_lat, pfi_lon, pfi_dist, pfi_len
    )
    assert list(np.unique(pfi_laps)) == [1, 2]
    for lnum in (1, 2):
        d_lap = pfi_dists[pfi_laps == lnum]
        assert np.all(np.abs(np.diff(d_lap)) < 10.0), f'Bridge jump detected on PFI lap {lnum}'
