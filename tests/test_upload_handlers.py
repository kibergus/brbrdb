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

import os
import csv
import json
import io
import math
import datetime
from typing import Any
import gzip
import brotli  # type: ignore[import-untyped]
from unittest.mock import patch, PropertyMock
from pathlib import Path
import struct
import numpy as np
import pandas as pd
import pytest
from werkzeug.exceptions import BadRequest, NotFound
import app
import _telemetry_native
import telemetry_brtc
import telemetry_store
import upload_handlers
from upload_handlers import (
    CSVSessionMetadata,
    StreamingByteReader,
    parse_json_metadata,
    merge_driver_summary,
)
from race_tools import assetto_corsa, rfactor
from database import db, config


@pytest.fixture(autouse=True)
def mock_upload_handlers_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upload_handlers, 'DATA_DIR', str(tmp_path))


def test_upload_endpoints_require_auth() -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['*']
            }
        }
    }
    with patch('auth.load_keys', return_value=mock_keys):
        # 1. No key -> should fail with 401
        response = client.post(
            '/api/upload/stream',
            json={},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 401
        assert response.get_json() == {'error': 'Unauthorized: Invalid or missing API key.'}

        # 2. Invalid key -> should fail with 401
        response = client.post(
            '/api/upload/stream',
            json={},
            headers={'X-API-Key': 'bad_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 401
        assert response.get_json() == {'error': 'Unauthorized: Invalid or missing API key.'}


def test_upload_endpoints_forbidden_acl() -> None:
    client = app.app.test_client()
    mock_keys = {
        'no_upload_key': {
            'upload_sessions': None
        }
    }
    with patch('auth.load_keys', return_value=mock_keys):
        response = client.post(
            '/api/upload/stream',
            data='',
            headers={'X-API-Key': 'no_upload_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 403
        assert response.get_json() == {'error': 'Forbidden: No session upload permission.'}


def test_files_upload_endpoint() -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['*']
            }
        }
    }
    with (patch('auth.load_keys', return_value=mock_keys),
          patch('upload_handlers.populate_db.populate_single_session', return_value='session_123') as mock_populate):

        # 1. Missing files -> 400
        response = client.post(
            '/api/upload/files',
            data={},
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 400
        assert response.get_json() == {'error': 'Missing metadata or results files.'}

        # 2. Driver not allowed in ACL -> 403
        metadata = {
            'league': 'kartsim',
            'class_name': 'cadet',
            'track_name': 'Rowrah',
            'session_name': 'Practice',
            'session_start_datetime': '2026-05-10 14:30'
        }
        results_csv = 'Pos,Positions Gained,No,Name,Laps,Time\n1,0,10,Driver B,5,5:00.000\n'
        data = {
            'metadata': (io.BytesIO(json.dumps(metadata).encode('utf-8')), 'metadata.json'),
            'results': (io.BytesIO(results_csv.encode('utf-8')), 'results.csv')
        }
        response = client.post(
            '/api/upload/files',
            data=data,
            content_type='multipart/form-data',
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 403
        assert 'is not permitted' in response.get_json()['error']

        # 3. Successful upload -> 200
        results_csv_ok = 'Pos,Positions Gained,No,Name,Laps,Time\n1,0,10,Driver A,5,5:00.000\n'
        data_ok = {
            'metadata': (io.BytesIO(json.dumps(metadata).encode('utf-8')), 'metadata.json'),
            'results': (io.BytesIO(results_csv_ok.encode('utf-8')), 'results.csv')
        }
        response = client.post(
            '/api/upload/files',
            data=data_ok,
            content_type='multipart/form-data',
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 200
        assert response.get_json() == {
            'message': 'Files uploaded and session imported successfully.',
            'session_id': 'session_123'
        }
        mock_populate.assert_called_once()

        # 4. Successful upload with list class_name and alias resolution -> 200
        metadata_list = {
            'league': 'kartsim',
            'class_name': ['KSP_IWC_RE_UK', 'cadet'],
            'track_name': 'Rowrah',
            'session_name': 'Practice',
            'session_start_datetime': '2026-05-10 14:30'
        }
        data_list = {
            'metadata': (io.BytesIO(json.dumps(metadata_list).encode('utf-8')), 'metadata.json'),
            'results': (io.BytesIO(results_csv_ok.encode('utf-8')), 'results.csv')
        }
        mock_populate.reset_mock()
        response = client.post(
            '/api/upload/files',
            data=data_list,
            content_type='multipart/form-data',
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 200
        mock_populate.assert_called_once()
        # Verify the saved metadata JSON contains resolved class names
        called_meta_path = mock_populate.call_args[0][0]
        with open(called_meta_path, 'r') as f:
            saved_meta = json.load(f)
        assert saved_meta['class_name'] == ['iame_waterswift_restricted_cadet_uk', 'cadet']


def test_stream_upload_flow() -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['*']
            },
            'see_telemetry': True
        }
    }

    # Stream a raw CSV with all metadata in the header
    csv_data = (
        'Track name,Rowrah\n'
        'Date,2026-05-10\n'
        'Time,14:30:00\n'
        'Driver name,Driver A\n'
        'League,kartsim\n'
        'Class,cadet\n'
        'Session,Practice\n'
        '\n'
        'Time,Latitude,Longitude,Speed,Lap\n'
        '2026-05-10T14:30:00.000Z,54.123,-3.123,10.0,1\n'
    )

    # Stream a raw CSV with a forbidden driver in the header
    csv_data_forbidden = (
        'Track name,Rowrah\n'
        'Date,2026-05-10\n'
        'Time,14:30:00\n'
        'Driver name,Driver B\n'
        'League,kartsim\n'
        'Class,cadet\n'
        'Session,Practice\n'
        '\n'
        'Time,Latitude,Longitude,Speed,Lap\n'
        '2026-05-10T14:30:00.000Z,54.123,-3.123,10.0,1\n'
    )

    with patch('auth.load_keys', return_value=mock_keys):
        # 1. Test forbidden driver check
        response = client.post(
            '/api/upload/stream',
            data=csv_data_forbidden,
            headers={
                'X-API-Key': 'test_key'
            },
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 403
        assert 'Forbidden: Upload for driver' in response.get_json()['error']

        # 2. Test successful stream upload flow
        patch_path = 'upload_handlers.populate_db.populate_single_session'
        with patch(patch_path, return_value='session_stream_123') as mock_populate:
            with patch('upload_handlers.db.get_track', return_value={}) as mock_get_track:
                response = client.post(
                    '/api/upload/stream',
                    data=csv_data,
                    headers={
                        'X-API-Key': 'test_key'
                    },
                    environ_base={'REMOTE_ADDR': '192.168.1.100'}
                )
                assert response.status_code == 200
                assert response.get_json() == {
                    'message': 'Session completed and imported successfully.',
                    'session_id': 'session_stream_123'
                }
                mock_populate.assert_called_once()
                mock_get_track.assert_called()

        # 3. Test successful stream upload flow again
        with patch(patch_path, return_value='session_stream_456') as mock_populate:
            with patch('upload_handlers.db.get_track', return_value={}) as mock_get_track:
                response = client.post(
                    '/api/upload/stream',
                    data=csv_data,
                    headers={
                        'X-API-Key': 'test_key'
                    },
                    environ_base={'REMOTE_ADDR': '192.168.1.100'}
                )
                assert response.status_code == 200
                assert response.get_json() == {
                    'message': 'Session completed and imported successfully.',
                    'session_id': 'session_stream_456'
                }
                mock_populate.assert_called_once()
                mock_get_track.assert_called()


def test_streaming_line_reader() -> None:
    test_text = 'Track name,Rowrah\nDate,2026-05-10\nTime,14:30:00\nNo newline at end'
    expected_lines = ['Track name,Rowrah\n', 'Date,2026-05-10\n', 'Time,14:30:00\n', 'No newline at end']

    # 1. Uncompressed
    reader_raw = StreamingByteReader(io.BytesIO(test_text.encode('utf-8')))
    lines_raw = []
    while (line := reader_raw.readline()) is not None:
        lines_raw.append(line)
    assert lines_raw == expected_lines

    # 2. Gzip
    gz_data = gzip.compress(test_text.encode('utf-8'))
    reader_gz = StreamingByteReader(io.BytesIO(gz_data), content_encoding='gzip')
    lines_gz = []
    while (line := reader_gz.readline()) is not None:
        lines_gz.append(line)
    assert lines_gz == expected_lines

    # 3. Brotli ('br' and 'brotli')
    br_data = brotli.compress(test_text.encode('utf-8'))
    reader_br = StreamingByteReader(io.BytesIO(br_data), content_encoding='br')
    lines_br = []
    while (line := reader_br.readline()) is not None:
        lines_br.append(line)
    assert lines_br == expected_lines

    reader_brotli = StreamingByteReader(io.BytesIO(br_data), content_encoding='brotli')
    lines_brotli = []
    while (line := reader_brotli.readline()) is not None:
        lines_brotli.append(line)
    assert lines_brotli == expected_lines

    # 4. Multi-chunk incremental streaming (feed 5 bytes at a time)
    class SmallChunkStream:
        def __init__(self, data: bytes, chunk_size: int = 5) -> None:
            self.data = data
            self.chunk_size = chunk_size
            self.pos = 0

        def read(self, size: int = -1) -> bytes:
            if self.pos >= len(self.data):
                return b''
            read_len = min(self.chunk_size, len(self.data) - self.pos)
            chunk = self.data[self.pos:self.pos + read_len]
            self.pos += read_len
            return chunk

    reader_chunked_gz = StreamingByteReader(SmallChunkStream(gz_data, 7), content_encoding='gzip')
    lines_chunked_gz = []
    while (line := reader_chunked_gz.readline()) is not None:
        lines_chunked_gz.append(line)
    assert lines_chunked_gz == expected_lines

    reader_chunked_br = StreamingByteReader(SmallChunkStream(br_data, 7), content_encoding='br')
    lines_chunked_br = []
    while (line := reader_chunked_br.readline()) is not None:
        lines_chunked_br.append(line)
    assert lines_chunked_br == expected_lines

    # 5. Unsupported Content-Encoding
    with pytest.raises(BadRequest) as exc_info:
        StreamingByteReader(io.BytesIO(b'abc'), content_encoding='zstd')
    assert 'Unsupported Content-Encoding' in str(exc_info.value)

    # 6. Corrupted gzip data
    reader_corrupted_gz = StreamingByteReader(io.BytesIO(b'not a gzip stream'), content_encoding='gzip')
    with pytest.raises(BadRequest) as exc_info:
        reader_corrupted_gz.readline()
    assert 'Decompression error' in str(exc_info.value)

    # 7. Truncated brotli stream
    reader_truncated_br = StreamingByteReader(io.BytesIO(br_data[:len(br_data) // 2]), content_encoding='br')
    with pytest.raises(BadRequest) as exc_info:
        while reader_truncated_br.readline() is not None:
            pass
    assert 'Decompression error' in str(exc_info.value)

    # 8. Decompressed size exceeds limit
    with patch('upload_handlers.MAX_METADATA_SIZE', 10):
        reader_limit = StreamingByteReader(io.BytesIO(gz_data), content_encoding='gzip')
        with pytest.raises(BadRequest) as exc_info:
            reader_limit.readline()
        assert 'exceeds maximum size limit' in str(exc_info.value)

    # 9. Invalid UTF-8 bytes
    invalid_utf8_gz = gzip.compress(b'\xff\xfe\xfd\n')
    reader_bad_utf8 = StreamingByteReader(io.BytesIO(invalid_utf8_gz), content_encoding='gzip')
    with pytest.raises(BadRequest) as exc_info:
        reader_bad_utf8.readline()
    assert 'Invalid UTF-8 encoding' in str(exc_info.value)


def test_stream_upload_compressed_gzip_and_brotli() -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['*']
            },
            'see_telemetry': True
        }
    }

    csv_data = (
        'Track name,Rowrah\n'
        'Date,2026-05-10\n'
        'Time,14:30:00\n'
        'Driver name,Driver A\n'
        'League,kartsim\n'
        'Class,cadet\n'
        'Session,Practice\n'
        '\n'
        'Time,Latitude,Longitude,Speed,Lap\n'
        '2026-05-10T14:30:00.000Z,54.123,-3.123,10.0,1\n'
    )
    csv_bytes = csv_data.encode('utf-8')

    with patch('auth.load_keys', return_value=mock_keys):
        patch_path = 'upload_handlers.populate_db.populate_single_session'

        # 1. Gzip compression
        gz_bytes = gzip.compress(csv_bytes)
        with patch(patch_path, return_value='session_stream_gz') as mock_populate:
            with patch('upload_handlers.db.get_track', return_value={}) as mock_get_track:
                response = client.post(
                    '/api/upload/stream',
                    data=gz_bytes,
                    headers={
                        'X-API-Key': 'test_key',
                        'Content-Encoding': 'gzip'
                    },
                    environ_base={'REMOTE_ADDR': '192.168.1.100'}
                )
                assert response.status_code == 200
                assert response.get_json() == {
                    'message': 'Session completed and imported successfully.',
                    'session_id': 'session_stream_gz'
                }
                mock_populate.assert_called_once()
                mock_get_track.assert_called()

        # 2. Brotli compression ('br')
        br_bytes = brotli.compress(csv_bytes)
        with patch(patch_path, return_value='session_stream_br') as mock_populate:
            with patch('upload_handlers.db.get_track', return_value={}) as mock_get_track:
                response = client.post(
                    '/api/upload/stream',
                    data=br_bytes,
                    headers={
                        'X-API-Key': 'test_key',
                        'Content-Encoding': 'br'
                    },
                    environ_base={'REMOTE_ADDR': '192.168.1.100'}
                )
                assert response.status_code == 200
                assert response.get_json() == {
                    'message': 'Session completed and imported successfully.',
                    'session_id': 'session_stream_br'
                }
                mock_populate.assert_called_once()
                mock_get_track.assert_called()

        # 3. Brotli compression ('brotli')
        with patch(patch_path, return_value='session_stream_brotli') as mock_populate:
            with patch('upload_handlers.db.get_track', return_value={}) as mock_get_track:
                response = client.post(
                    '/api/upload/stream',
                    data=br_bytes,
                    headers={
                        'X-API-Key': 'test_key',
                        'Content-Encoding': 'brotli'
                    },
                    environ_base={'REMOTE_ADDR': '192.168.1.100'}
                )
                assert response.status_code == 200
                assert response.get_json() == {
                    'message': 'Session completed and imported successfully.',
                    'session_id': 'session_stream_brotli'
                }
                mock_populate.assert_called_once()
                mock_get_track.assert_called()


def test_stream_upload_compressed_errors() -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['*']
            },
            'see_telemetry': True
        }
    }

    csv_data = (
        'Track name,Rowrah\n'
        'Date,2026-05-10\n'
        'Time,14:30:00\n'
        'Driver name,Driver A\n'
        'League,kartsim\n'
        'Class,cadet\n'
        'Session,Practice\n'
        '\n'
        'Time,Latitude,Longitude,Speed,Lap\n'
        '2026-05-10T14:30:00.000Z,54.123,-3.123,10.0,1\n'
    )

    with patch('auth.load_keys', return_value=mock_keys):
        # 1. Corrupted gzip body
        response = client.post(
            '/api/upload/stream',
            data=b'not_gzip_binary_data',
            headers={
                'X-API-Key': 'test_key',
                'Content-Encoding': 'gzip'
            },
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 400
        assert 'Decompression error' in response.get_json()['error']

        # 2. Corrupted brotli body
        response = client.post(
            '/api/upload/stream',
            data=b'not_brotli_binary_data',
            headers={
                'X-API-Key': 'test_key',
                'Content-Encoding': 'br'
            },
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 400
        assert 'Decompression error' in response.get_json()['error']

        # 3. Unsupported Content-Encoding
        response = client.post(
            '/api/upload/stream',
            data=b'raw_data',
            headers={
                'X-API-Key': 'test_key',
                'Content-Encoding': 'unknown_encoding'
            },
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 400
        assert 'Unsupported Content-Encoding' in response.get_json()['error']

        # 4. Decompression bomb / exceeding MAX_METADATA_SIZE
        gz_bytes = gzip.compress(csv_data.encode('utf-8'))
        with patch('upload_handlers.MAX_METADATA_SIZE', 10):
            response = client.post(
                '/api/upload/stream',
                data=gz_bytes,
                headers={
                    'X-API-Key': 'test_key',
                    'Content-Encoding': 'gzip'
                },
                environ_base={'REMOTE_ADDR': '192.168.1.100'}
            )
            assert response.status_code == 400
            assert 'exceeds maximum size limit' in response.get_json()['error']


def test_stream_upload_missing_or_invalid_params() -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['*']
            },
            'see_telemetry': True
        }
    }

    with patch('auth.load_keys', return_value=mock_keys):
        # Missing all parameters
        response = client.post(
            '/api/upload/stream',
            data='',
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 400
        assert response.get_json() == {'error': 'League is missing'}

        # Missing one parameter (e.g. Class)
        csv_missing_class = (
            'Track name,Rowrah\n'
            'Date,2026-05-10\n'
            'Time,14:30:00\n'
            'Driver name,Driver A\n'
            'League,kartsim\n'
            'Session,Practice\n'
            '\n'
            'Time,Latitude,Longitude,Speed,Lap\n'
            '2026-05-10T14:30:00.000Z,54.123,-3.123,10.0,1\n'
        )
        response = client.post(
            '/api/upload/stream',
            data=csv_missing_class,
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 400
        assert response.get_json() == {'error': 'Class is missing'}

        # Invalid session_start_datetime format
        csv_invalid_date = (
            'Track name,Rowrah\n'
            'Date,invalid-date\n'
            'Time,14:30:00\n'
            'Driver name,Driver A\n'
            'League,kartsim\n'
            'Class,cadet\n'
            'Session,Practice\n'
            '\n'
            'Time,Latitude,Longitude,Speed,Lap\n'
            '2026-05-10T14:30:00.000Z,54.123,-3.123,10.0,1\n'
        )
        response = client.post(
            '/api/upload/stream',
            data=csv_invalid_date,
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 400
        assert response.get_json() == {
            'error': (
                'Invalid session_start_datetime format. Must be YYYY-MM-DD HH:MM, '
                'YYYY-MM-DD HH:MM:SS[.fff], or ISO 8601 with timezone (e.g. '
                'YYYY-MM-DDTHH:MM:SS+00:00 or ...Z).'
            )
        }


def test_stream_upload_league_forbidden() -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['rotax']
            }
        }
    }
    csv_data = (
        'Track name,Rowrah\n'
        'Date,2026-05-10\n'
        'Time,14:30:00\n'
        'Driver name,Driver A\n'
        'League,kartsim\n'
        'Class,cadet\n'
        'Session,Practice\n'
        '\n'
        'Time,Latitude,Longitude,Speed,Lap\n'
        '2026-05-10T14:30:00.000Z,54.123,-3.123,10.0,1\n'
    )
    with patch('auth.load_keys', return_value=mock_keys):
        response = client.post(
            '/api/upload/stream',
            data=csv_data,
            headers={
                'X-API-Key': 'test_key'
            },
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 403
        assert "Upload for league 'kartsim' is not permitted" in response.get_json()['error']


def test_files_upload_league_forbidden() -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['rotax']
            }
        }
    }
    with patch('auth.load_keys', return_value=mock_keys):
        metadata = {
            'league': 'kartsim',
            'class_name': 'cadet',
            'track_name': 'Rowrah',
            'session_name': 'Practice',
            'session_start_datetime': '2026-05-10 14:30'
        }
        results_csv = 'Pos,Positions Gained,No,Name,Laps,Time\n1,0,10,Driver A,5,5:00.000\n'
        data = {
            'metadata': (io.BytesIO(json.dumps(metadata).encode('utf-8')), 'metadata.json'),
            'results': (io.BytesIO(results_csv.encode('utf-8')), 'results.csv')
        }
        response = client.post(
            '/api/upload/files',
            data=data,
            content_type='multipart/form-data',
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 403
        assert "Upload for league 'kartsim' is not permitted" in response.get_json()['error']


def test_stream_upload_overwrite_existing_session_forbidden() -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['*']
            }
        }
    }
    csv_data = (
        'Track name,Rowrah\n'
        'Date,2026-05-10\n'
        'Time,14:30:00\n'
        'Driver name,Driver A\n'
        'League,kartsim\n'
        'Class,cadet\n'
        'Session,Practice\n'
        '\n'
        'Time,Latitude,Longitude,Speed,Lap\n'
        '2026-05-10T14:30:00.000Z,54.123,-3.123,10.0,1\n'
    )
    mock_df = pd.DataFrame([{'SessionID': '14_30_practice', 'Name': 'Driver B'}])
    with (patch('auth.load_keys', return_value=mock_keys),
          patch('race_db.RaceDB.load', return_value=mock_df)):
        response = client.post(
            '/api/upload/stream',
            data=csv_data,
            headers={
                'X-API-Key': 'test_key'
            },
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 403
        assert "You do not have permission to upload for driver 'Driver B'" in response.get_json()['error']


def test_files_upload_overwrite_existing_session_forbidden() -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['*']
            }
        }
    }
    mock_df = pd.DataFrame([{'SessionID': '14_30_practice', 'Name': 'Driver B'}])
    with (patch('auth.load_keys', return_value=mock_keys),
          patch('race_db.RaceDB.load', return_value=mock_df)):
        metadata = {
            'league': 'kartsim',
            'class_name': 'cadet',
            'track_name': 'Rowrah',
            'session_name': 'Practice',
            'session_start_datetime': '2026-05-10 14:30'
        }
        results_csv = 'Pos,Positions Gained,No,Name,Laps,Time\n1,0,10,Driver A,5,5:00.000\n'
        data = {
            'metadata': (io.BytesIO(json.dumps(metadata).encode('utf-8')), 'metadata.json'),
            'results': (io.BytesIO(results_csv.encode('utf-8')), 'results.csv')
        }
        response = client.post(
            '/api/upload/files',
            data=data,
            content_type='multipart/form-data',
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 403
        assert "You do not have permission to upload for driver 'Driver B'" in response.get_json()['error']


def test_stream_upload_exceeds_max_size_header() -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['*']
            }
        }
    }
    with patch('auth.load_keys', return_value=mock_keys):
        # Set MAX_METADATA_SIZE to 10 bytes for testing
        with patch('upload_handlers.MAX_METADATA_SIZE', 10):
            response = client.post(
                '/api/upload/stream',
                headers={
                    'X-API-Key': 'test_key',
                    'Content-Length': '11'
                },
                data='12345678901',
                environ_base={'REMOTE_ADDR': '192.168.1.100'}
            )
            assert response.status_code == 400
            assert 'exceeds' in response.get_json()['error']


def test_stream_upload_exceeds_max_size_stream() -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['*']
            }
        }
    }
    with patch('auth.load_keys', return_value=mock_keys):
        with patch('upload_handlers.MAX_METADATA_SIZE', 10):
            response = client.post(
                '/api/upload/stream',
                headers={
                    'X-API-Key': 'test_key'
                },
                input_stream=io.BytesIO(b'12345678901'),
                environ_base={'REMOTE_ADDR': '192.168.1.100'}
            )
            assert response.status_code == 400
            assert 'exceeds' in response.get_json()['error']


def test_interpolate_lap_distances() -> None:
    # 4-point square centerline
    centerline = [
        {'lat': 0.0, 'lon': 0.0, 'dist': 0.0},
        {'lat': 0.0, 'lon': 0.1, 'dist': 10.0},
        {'lat': 0.1, 'lon': 0.1, 'dist': 20.0},
        {'lat': 0.1, 'lon': 0.0, 'dist': 30.0}
    ]
    lap_length = 40.0

    # 3 points along the first segment (0, 0) -> (0, 0.1)
    # Point 1 is at 25% of the segment (0.0, 0.025) -> dist should be 2.5
    # Point 2 is at 50% of the segment (0.0, 0.05) -> dist should be 5.0
    # Point 3 is at 75% of the segment (0.0, 0.075) -> dist should be 7.5
    lat_arr = np.array([0.0, 0.0, 0.0])
    lon_arr = np.array([0.025, 0.05, 0.075])
    lap_col = np.array([1, 1, 1])

    cl_lat = np.array([p['lat'] for p in centerline])
    cl_lon = np.array([p['lon'] for p in centerline])

    lats_v = lat_arr[:, None]
    lons_v = lon_arr[:, None]

    # We use a latitude of 0.0, so cos(0) = 1.0 (no distortion)
    cos_lat_track = 1.0
    d2_matrix = (cl_lat[None, :] - lats_v)**2 + ((cl_lon[None, :] - lons_v) * cos_lat_track)**2

    dists = upload_handlers.interpolate_lap_distances(
        lat_arr, lon_arr, lap_col, centerline, lap_length, d2_matrix
    )

    # We expect close to [2.5, 5.0, 7.5]
    np.testing.assert_allclose(dists, [2.5, 5.0, 7.5], rtol=1e-5)


def test_process_telemetry_derivative_data_dynamic_freq() -> None:
    # 100 Hz sampling (10 ms interval)
    records = []
    # Create two laps: lap 1 has 100 points, lap 2 has 200 points
    start_dt = datetime.datetime(2026, 6, 6, 21, 35, 51)

    # Lap 1: 100 points (from t=0ms to t=990ms, elapsed time = 990ms)
    for i in range(100):
        t = start_dt + datetime.timedelta(milliseconds=i*10)
        records.append({
            'Time': t.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z',
            'Latitude': 54.123,
            'Longitude': -3.123,
            'Speed': 10.0,
            'Lap': 1,
            'LapDistance': float(i)
        })

    # Lap 2: 200 points (from t=1000ms to t=2990ms, elapsed time = 1990ms)
    for i in range(200):
        t = start_dt + datetime.timedelta(milliseconds=(100 + i)*10)
        records.append({
            'Time': t.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z',
            'Latitude': 54.123,
            'Longitude': -3.123,
            'Speed': 10.0,
            'Lap': 2,
            'LapDistance': float(i)
        })

    session_info = upload_handlers.CSVSessionMetadata(
        driver_name='Driver A',
        track_name='Rowrah',
        league='kartsim',
        class_name='cadet',
        session_name='Practice',
        session_start_datetime=start_dt,
        kart_number='None',
        track_conditions='Dry',
        temperature='20',
        weather='Sunny'
    )

    with (patch('upload_handlers.db.get_track', return_value={}),
          patch('upload_handlers.is_lap_valid', return_value=True)):
        df_telemetry, metadata_json, df_summary = upload_handlers.process_telemetry_derivative_data(
            records, session_info, '/tmp'
        )

        # Lap 1: elapsed time is 0.99s.
        # Lap 2: elapsed time is 1.99s.
        assert df_summary['Lap 1'].values[0] == '0.990'
        assert df_summary['Lap 2'].values[0] == '1.990'


def test_stream_upload_pruning_and_merging(tmp_path: Path) -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['*']
            },
            'see_telemetry': True
        }
    }

    # Use a temporary directory for DATA_DIR
    temp_data_dir = str(tmp_path)

    # We need to pre-create some telemetry in the temporary directory.
    # The session start datetime is 2026-05-10 14:30.
    # The meeting folder will be 2026_05_10_rowrah.
    # The telemetry file will be under:
    # cadet/2026_05_10_rowrah/telemetry/14_30_practice_driver_a.csv
    meeting_dir = os.path.join(temp_data_dir, 'kartsim', 'cadet', '2026_05_10_rowrah')
    telemetry_dir = os.path.join(meeting_dir, 'telemetry')
    os.makedirs(telemetry_dir, exist_ok=True)
    telemetry_path = os.path.join(telemetry_dir, '14_30_practice_driver_a.csv')

    # Pre-existing telemetry file with timestamps:
    # 2026-05-10T14:30:00.000Z
    # 2026-05-10T14:30:01.000Z
    # 2026-05-10T14:30:02.000Z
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
    with open(telemetry_path, 'w', encoding='utf-8') as f:
        f.write(pre_existing_csv)

    # New uploaded stream starting at 2026-05-10T14:30:01.500Z:
    # This means the minimal timestamp in the upload is 14:30:01.500.
    # Pre-existing timestamps >= 14:30:01.500 should be deleted (i.e. point 3 at 14:30:02.000Z).
    # Pre-existing timestamps < 14:30:01.500 should be kept (i.e. point 1 at 14:30:00.000Z, point 2 at 14:30:01.000Z).
    new_upload_csv = (
        'Track name,Rowrah\n'
        'Date,2026-05-10\n'
        'Time,14:30:00\n'
        'Driver name,Driver A\n'
        'League,kartsim\n'
        'Class,cadet\n'
        'Session,Practice\n'
        '\n'
        'Time,Latitude,Longitude,Speed,Lap\n'
        '2026-05-10T14:30:01.500Z,54.1245,-3.1245,11.5,1\n'
        '2026-05-10T14:30:02.500Z,54.1255,-3.1255,12.5,1\n'
    )

    with (patch('auth.load_keys', return_value=mock_keys),
          patch('upload_handlers.DATA_DIR', temp_data_dir),
          patch('upload_handlers.db.get_track', return_value={}),
          patch('upload_handlers.populate_db.populate_single_session', return_value='session_merged_123')):

        response = client.post(
            '/api/upload/stream',
            data=new_upload_csv,
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 200

    # Let's verify the final merged telemetry CSV file.
    # It should contain:
    # - Point 1 (14:30:00.000Z) from pre-existing
    # - Point 2 (14:30:01.000Z) from pre-existing
    # - New Point 1 (14:30:01.500Z) from new upload
    # - New Point 2 (14:30:02.500Z) from new upload
    # - Point 3 (14:30:02.000Z) should be GONE (deleted).

    # Verify new segment was written into .active/_primary and merged view prunes/merges cleanly
    active_prim = os.path.join(telemetry_dir, '14_30_practice_driver_a.active', '_primary')
    assert os.path.isdir(active_prim)
    assert any(fn.endswith('.brt1') for fn in os.listdir(active_prim))

    exported = telemetry_store.export_session_csv(telemetry_dir, '14_30_practice_driver_a', track_data={})
    assert exported is not None
    lines = exported.splitlines()

    # Find the data start
    blank_idx = -1
    for idx, line in enumerate(lines):
        if not line.strip():
            blank_idx = idx
            break

    data_lines = lines[blank_idx + 1:]
    reader = csv.DictReader(data_lines)
    records = list(reader)

    assert len(records) == 4

    # Check timestamps and order
    assert records[0]['Time'] == '2026-05-10T14:30:00.000Z'
    assert records[1]['Time'] == '2026-05-10T14:30:01.000Z'
    assert records[2]['Time'] == '2026-05-10T14:30:01.500Z'
    assert records[3]['Time'] == '2026-05-10T14:30:02.500Z'


def test_is_lap_valid_llandow_session() -> None:
    """Tests lap splitting and lap validity for Llandow telemetry session (testdata/llandow.csv).

    Verifies that:
    - Normal full laps (laps 2 through 13) are evaluated as valid (True).
    - Shortened/off-track laps (lap 14 cutthrough and lap 15 carpark) are evaluated as invalid (False).
    """
    testdata_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), '..', 'testdata', 'llandow.csv')
    )
    with open(testdata_path, 'r', encoding='utf-8') as f:
        content = f.read()

    records, _ = upload_handlers.parse_streamed_csv_records(content)
    reader = csv.reader(content.splitlines())
    rows = list(reader)
    blank_idx = next(
        i for i, r in enumerate(rows)
        if not r or all(cell.strip() == '' for cell in r)
    )
    session_info = upload_handlers.parse_csv_metadata_rows(rows[:blank_idx])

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

    validity = {}
    for lap_num in lap_numbers:
        lap_dists = (
            df_telemetry[df_telemetry['Lap'].astype(int) == lap_num]['Lap Distance']
            .astype(float)
            .values
        )
        validity[lap_num] = upload_handlers.is_lap_valid(lap_dists, turns, lap_length)

    # Full laps 2..13 must be valid
    for lap_num in range(2, 14):
        assert validity[lap_num] is True, f'Lap {lap_num} should be valid'

    # Laps 14 and 15 (if present) are cutthrough / carpark laps and must NOT be valid
    assert validity[14] is False, 'Lap 14 (cutthrough shortcut) should be invalid'
    if 15 in validity:
        assert validity[15] is False, 'Lap 15 (carpark section) should be invalid'


def test_stream_upload_preserves_alphatiming_session(tmp_path: Path) -> None:
    """Verifies that streaming telemetry for a session with pre-existing AlphaTiming data
    saves the driver's telemetry file without overwriting the official metadata, summary CSV, or DB session.
    """
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['*']
            }
        }
    }

    temp_data_dir = str(tmp_path)
    meeting_dir = os.path.join(temp_data_dir, 'club100', 'cadet', '2026_05_10_rowrah')
    os.makedirs(meeting_dir, exist_ok=True)

    meta_path = os.path.join(meeting_dir, '14_30_practice_metadata.json')
    summary_path = os.path.join(meeting_dir, '14_30_practice.csv')

    official_meta = {
        'alphatiming_url': 'https://results.alphatiming.co.uk/club100/e/123/s/456/result',
        'session_start_datetime': '2026-05-10 14:30',
        'track_name': 'Rowrah',
        'league': 'club100',
        'class_name': 'cadet',
        'session_name': 'Practice'
    }
    with open(meta_path, 'w', encoding='utf-8') as f:
        json.dump(official_meta, f, indent=4)

    official_summary_csv = (
        'Pos,Positions Gained,No,Name,Laps,Time,Gap,Best,On,Lap 1,Lap 2\n'
        '1,0,10,Driver B,2,2:00.000,,1:00.000,1,1:00.000,1:00.000\n'
        '2,0,12,Driver A,2,2:00.000,0.000,1:00.000,1,1:00.000,1:00.000\n'
    )
    with open(summary_path, 'w', encoding='utf-8') as f:
        f.write(official_summary_csv)

    gopro_csv_data = (
        'Track name,Rowrah\n'
        'Date,2026-05-10\n'
        'Time,14:30:00\n'
        'Driver name,Driver A\n'
        'League,club100\n'
        'Class,cadet\n'
        'Session,Practice\n'
        '\n'
        'Time,Latitude,Longitude,Speed,Lap\n'
        '2026-05-10T14:30:00.000Z,54.123,-3.123,10.0,1\n'
    )

    with (patch('auth.load_keys', return_value=mock_keys),
          patch('upload_handlers.DATA_DIR', temp_data_dir),
          patch('upload_handlers.db.get_track', return_value={}),
          patch('upload_handlers.populate_db.populate_single_session') as mock_populate):

        response = client.post(
            '/api/upload/stream',
            data=gopro_csv_data,
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 200
        assert response.get_json()['session_id'] == '2026_05_10_rowrah_14_30_practice'

        # populate_single_session should NOT have been called (preserving official DB session)
        mock_populate.assert_not_called()

    # Metadata JSON should retain original alphatiming_url
    with open(meta_path, 'r', encoding='utf-8') as f:
        saved_meta = json.load(f)
    assert saved_meta['alphatiming_url'] == 'https://results.alphatiming.co.uk/club100/e/123/s/456/result'

    # Summary CSV should retain official results for all drivers
    with open(summary_path, 'r', encoding='utf-8') as f:
        saved_summary = f.read()
    assert saved_summary == official_summary_csv

    # Telemetry active segment for Driver A should be created (no intermediate CSV written to disk)
    telemetry_dir = os.path.join(meeting_dir, 'telemetry')
    assert not os.path.exists(os.path.join(telemetry_dir, '14_30_practice_driver_a.csv'))
    assert '14_30_practice_driver_a' in telemetry_store.list_driver_stems(telemetry_dir)


def test_process_telemetry_derivative_data_resolves_track_alias() -> None:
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
        session_info = upload_handlers.CSVSessionMetadata(
            track_name=track_name,
            session_name='Practice',
            driver_name='Driver A',
            league='kartsim',
            class_name='iame_waterswift_restricted_cadet_uk',
            session_start_datetime=datetime.datetime(2026, 8, 17, 18, 45),
        )

        df_telemetry, metadata_json, _ = upload_handlers.process_telemetry_derivative_data(
            records, session_info, config['data_dir']
        )
        assert not df_telemetry.empty
        assert 'Latitude' in df_telemetry.columns
        assert 'Longitude' in df_telemetry.columns
        assert np.all(df_telemetry['Latitude'] != 0.0), f"Latitude is 0 for track '{track_name}'"
        assert np.all(df_telemetry['Longitude'] != 0.0), f"Longitude is 0 for track '{track_name}'"
        if track_name == 'GYG Championship Pro Circuit':
            assert metadata_json['track_name'] == 'Glan Y Gors'


def test_process_telemetry_derivative_data_does_not_inject_missing_columns() -> None:
    records = [
        {
            'Time': '2026-08-02T11:18:00.000Z',
            'Latitude': 51.4335,
            'Longitude': -3.4960,
            'Speed': 15.0,
            'GForceLat': 0.5,
            'GForceLon': 0.2
        },
        {
            'Time': '2026-08-02T11:18:00.100Z',
            'Latitude': 51.4336,
            'Longitude': -3.4961,
            'Speed': 15.5,
            'GForceLat': 0.6,
            'GForceLon': 0.3
        }
    ]
    session_info = upload_handlers.CSVSessionMetadata(
        track_name='Llandow',
        session_name='Practice',
        driver_name='Driver A',
        league='club100_south',
        class_name='cadet_lw',
        session_start_datetime=datetime.datetime(2026, 8, 2, 11, 18),
    )

    with (patch('upload_handlers.db.get_track', return_value={}),
          patch('upload_handlers.is_lap_valid', return_value=True)):
        df_telemetry, _, _ = upload_handlers.process_telemetry_derivative_data(
            records, session_info, '/tmp'
        )

        assert 'Throttle' not in df_telemetry.columns
        assert 'Brake' not in df_telemetry.columns
        assert 'Steering Angle' not in df_telemetry.columns
        assert 'RPS FL' not in df_telemetry.columns
        assert 'Tyre Load FL' not in df_telemetry.columns
        assert 'Ori Quat X' not in df_telemetry.columns
        assert 'Toe FL' not in df_telemetry.columns
        assert 'Direction of Travel' not in df_telemetry.columns
        assert 'Speed' in df_telemetry.columns
        assert 'GForceLat' in df_telemetry.columns
        assert 'GForceLon' in df_telemetry.columns


def test_process_telemetry_derivative_data_empty_lat_lon_strings() -> None:
    records = [
        {
            'Time': '2026-09-05T09:21:00.000Z',
            'Latitude': '',
            'Longitude': '',
            'Speed': '',
            'GForceLat': '0.086',
            'GForceLon': '-0.076'
        },
        {
            'Time': '2026-09-05T09:21:00.100Z',
            'Latitude': '50.8523',
            'Longitude': '-2.5831',
            'Speed': '12.5',
            'GForceLat': '0.12',
            'GForceLon': '0.05'
        }
    ]
    session_info = upload_handlers.CSVSessionMetadata(
        track_name='Clay Pigeon',
        session_name='Practice',
        driver_name='Driver A',
        league='fat_pro',
        class_name='cadet',
        session_start_datetime=datetime.datetime(2026, 9, 5, 9, 21),
    )

    with (patch('upload_handlers.db.get_track', return_value={}),
          patch('upload_handlers.is_lap_valid', return_value=True)):
        df_telemetry, metadata_json, _ = upload_handlers.process_telemetry_derivative_data(
            records, session_info, '/tmp'
        )

        assert len(df_telemetry) == 2
        assert df_telemetry.iloc[0]['Latitude'] == ''
        assert df_telemetry.iloc[0]['Longitude'] == ''
        assert float(df_telemetry.iloc[1]['Latitude']) == 50.8523
        assert float(df_telemetry.iloc[1]['Longitude']) == -2.5831


def test_process_telemetry_derivative_data_gyroscope_channels() -> None:
    records = [
        {
            'Time': '2026-09-05T09:21:00.000Z',
            'Latitude': '50.8523',
            'Longitude': '-2.5831',
            'Speed': '12.5',
            'Yaw Rate': '15.2345',
            'Pitch Rate': '-2.100',
            'Roll Rate': '0.5'
        },
        {
            'Time': '2026-09-05T09:21:00.100Z',
            'Latitude': '50.8524',
            'Longitude': '-2.5830',
            'Speed': '13.0',
            'Yaw Rate': '-10.5',
            'Pitch Rate': '0.0',
            'Roll Rate': '-0.2'
        }
    ]
    session_info = upload_handlers.CSVSessionMetadata(
        track_name='Clay Pigeon',
        session_name='Practice',
        driver_name='Driver A',
        league='fat_pro',
        class_name='cadet',
        session_start_datetime=datetime.datetime(2026, 9, 5, 9, 21),
    )

    with (patch('upload_handlers.db.get_track', return_value={}),
          patch('upload_handlers.is_lap_valid', return_value=True)):
        df_telemetry, _, _ = upload_handlers.process_telemetry_derivative_data(
            records, session_info, '/tmp'
        )

        assert 'Yaw Rate' in df_telemetry.columns
        assert 'Pitch Rate' in df_telemetry.columns
        assert 'Roll Rate' in df_telemetry.columns

        assert df_telemetry.iloc[0]['Yaw Rate'] == '15.235'
        assert df_telemetry.iloc[0]['Pitch Rate'] == '-2.100'
        assert df_telemetry.iloc[0]['Roll Rate'] == '0.500'

        assert df_telemetry.iloc[1]['Yaw Rate'] == '-10.500'
        assert df_telemetry.iloc[1]['Pitch Rate'] == '0.000'
        assert df_telemetry.iloc[1]['Roll Rate'] == '-0.200'


def test_process_telemetry_derivative_data_does_not_inject_gyro_channels() -> None:
    records = [
        {
            'Time': '2026-09-05T09:21:00.000Z',
            'Latitude': '50.8523',
            'Longitude': '-2.5831',
            'Speed': '12.5'
        }
    ]
    session_info = upload_handlers.CSVSessionMetadata(
        track_name='Clay Pigeon',
        session_name='Practice',
        driver_name='Driver A',
        league='fat_pro',
        class_name='cadet',
        session_start_datetime=datetime.datetime(2026, 9, 5, 9, 21),
    )

    with (patch('upload_handlers.db.get_track', return_value={}),
          patch('upload_handlers.is_lap_valid', return_value=True)):
        df_telemetry, _, _ = upload_handlers.process_telemetry_derivative_data(
            records, session_info, '/tmp'
        )

        assert 'Yaw Rate' not in df_telemetry.columns
        assert 'Pitch Rate' not in df_telemetry.columns
        assert 'Roll Rate' not in df_telemetry.columns


def test_stream_upload_with_gyroscope_data(tmp_path: Path) -> None:
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['*']
            },
            'see_telemetry': True
        }
    }
    client = app.app.test_client()
    temp_data_dir = str(tmp_path)

    csv_data = (
        'Track name,Rowrah\n'
        'Date,2026-05-10\n'
        'Time,14:30:00\n'
        'Driver name,Driver A\n'
        'League,club100\n'
        'Class,cadet\n'
        'Session,Practice\n'
        '\n'
        'Time,Latitude,Longitude,Speed,Yaw Rate,Pitch Rate,Roll Rate\n'
        '2026-05-10T14:30:00.000Z,54.123,-3.123,10.0,12.345,-1.200,0.500\n'
        '2026-05-10T14:30:00.100Z,54.124,-3.122,12.0,14.500,-1.100,0.450\n'
    )

    with (patch('auth.load_keys', return_value=mock_keys),
          patch('upload_handlers.DATA_DIR', temp_data_dir),
          patch('upload_handlers.db.get_track', return_value={}),
          patch('upload_handlers.populate_db.populate_single_session', return_value='session_123')):

        response = client.post(
            '/api/upload/stream',
            data=csv_data,
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 200

        # Check that saved telemetry segment has gyroscope columns (and no .csv written on disk)
        telemetry_dir = tmp_path / 'club100' / 'cadet' / '2026_05_10_rowrah' / 'telemetry'
        assert list(telemetry_dir.glob('*.csv')) == []
        stems = telemetry_store.list_driver_stems(str(telemetry_dir))
        assert len(stems) == 1

        content = telemetry_store.export_session_csv(str(telemetry_dir), stems[0])
        assert content is not None
        assert 'Yaw Rate' in content
        assert 'Pitch Rate' in content
        assert 'Roll Rate' in content
        assert '12.345' in content
        assert '-1.200' in content


def test_parse_csv_metadata_rows_distance_to_rear_axle() -> None:
    rows = [
        ['Track name', 'Rowrah'],
        ['Date', '2026-05-10'],
        ['Time', '14:30:00'],
        ['Driver name', 'Driver A'],
        ['League', 'club100'],
        ['Class', 'cadet'],
        ['Session', 'Practice'],
        ['Distance to rear axle', '1.5'],
    ]
    meta = upload_handlers.parse_csv_metadata_rows(rows)
    assert meta.distance_to_rear_axle == 1.5

    # Missing distance
    rows_no_dist = [
        ['Track name', 'Rowrah'],
        ['Date', '2026-05-10'],
        ['Time', '14:30:00'],
        ['Driver name', 'Driver A'],
        ['League', 'club100'],
        ['Class', 'cadet'],
        ['Session', 'Practice'],
    ]
    meta_no_dist = upload_handlers.parse_csv_metadata_rows(rows_no_dist)
    assert meta_no_dist.distance_to_rear_axle is None

    # Invalid distance string
    rows_invalid = rows_no_dist + [['Distance to rear axle', 'invalid_num']]
    meta_invalid = upload_handlers.parse_csv_metadata_rows(rows_invalid)
    assert meta_invalid.distance_to_rear_axle is None


def test_process_telemetry_derivative_data_distance_to_rear_axle() -> None:
    session_info = upload_handlers.CSVSessionMetadata(
        driver_name='Driver A',
        track_name='Rowrah',
        league='club100',
        class_name='cadet',
        session_name='Practice',
        session_start_datetime=datetime.datetime(2026, 5, 10, 14, 30),
        distance_to_rear_axle=1.75
    )
    records = [
        {
            'Time': '2026-05-10T14:30:00.000Z',
            'Latitude': '54.123',
            'Longitude': '-3.123',
            'Speed': '10.0',
        }
    ]
    with patch('upload_handlers.db.get_track', return_value={}):
        _, metadata_json, _ = upload_handlers.process_telemetry_derivative_data(
            records, session_info, '/dummy/dir'
        )
        assert metadata_json.get('distance_to_rear_axle') == 1.75

    session_info_none = upload_handlers.CSVSessionMetadata(
        driver_name='Driver A',
        track_name='Rowrah',
        league='club100',
        class_name='cadet',
        session_name='Practice',
        session_start_datetime=datetime.datetime(2026, 5, 10, 14, 30),
        distance_to_rear_axle=None
    )
    with patch('upload_handlers.db.get_track', return_value={}):
        _, metadata_json_none, _ = upload_handlers.process_telemetry_derivative_data(
            records, session_info_none, '/dummy/dir'
        )
        assert 'distance_to_rear_axle' not in metadata_json_none


def test_stream_upload_with_distance_to_rear_axle(tmp_path: Path) -> None:
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['*']
            },
            'see_telemetry': True
        }
    }
    client = app.app.test_client()
    temp_data_dir = str(tmp_path)

    csv_data = (
        'Format,RaceBox CSV\n'
        'Data Source,GoPro Telemetry\n'
        'Track,Lydd Karting 2026\n'
        'Track name,Rowrah\n'
        'Date,2026-05-10\n'
        'Time,14:30:00\n'
        'Driver name,Driver A\n'
        'League,club100\n'
        'Class,cadet\n'
        'Session,Practice\n'
        'Distance to rear axle,1.5\n'
        '\n'
        'Time,Latitude,Longitude,Speed\n'
        '2026-05-10T14:30:00.000Z,54.123,-3.123,10.0\n'
        '2026-05-10T14:30:00.100Z,54.124,-3.122,12.0\n'
    )

    with (patch('auth.load_keys', return_value=mock_keys),
          patch('upload_handlers.DATA_DIR', temp_data_dir),
          patch('upload_handlers.db.get_track', return_value={}),
          patch('upload_handlers.populate_db.populate_single_session', return_value='session_123')):

        response = client.post(
            '/api/upload/stream',
            data=csv_data,
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 200

        meeting_dir = tmp_path / 'club100' / 'cadet' / '2026_05_10_rowrah'
        telemetry_dir = meeting_dir / 'telemetry'
        assert list(telemetry_dir.glob('*.csv')) == []
        stems = telemetry_store.list_driver_stems(str(telemetry_dir))
        assert len(stems) == 1

        content = telemetry_store.export_session_csv(str(telemetry_dir), stems[0])
        assert content is not None
        assert 'Distance to rear axle,1.5' in content

        meta_files = list(meeting_dir.glob('*_metadata.json'))
        assert len(meta_files) == 1
        with open(meta_files[0], 'r', encoding='utf-8') as f:
            meta_json = json.load(f)
        assert meta_json.get('distance_to_rear_axle') == 1.5


def test_parse_csv_metadata_rows_track_origin_headers() -> None:
    rows = [
        ['Track name', 'Monza'],
        ['Date', '2026-10-22'],
        ['Time', '08:56:35'],
        ['Driver name', 'Driver A'],
        ['League', 'acevo'],
        ['Class', 'Ferrari SF25'],
        ['Session', 'Practice'],
        ['Track configuration', 'GP'],
        ['Track Origin Latitude', '45.61389'],
        ['Track Origin Longitude', '9.28624'],
        ['Track Origin Heading', '180.5'],
    ]
    meta = upload_handlers.parse_csv_metadata_rows(rows)
    assert meta.track_configuration == 'GP'
    assert meta.origin is not None
    assert meta.origin.lat == 45.61389
    assert meta.origin.lon == 9.28624
    assert meta.origin.heading == 180.5

    # Missing optional headers
    rows_minimal = [
        ['Track name', 'Monza'],
        ['Date', '2026-10-22'],
        ['Time', '08:56:35'],
        ['Driver name', 'Driver A'],
        ['League', 'acevo'],
        ['Class', 'Ferrari SF25'],
        ['Session', 'Practice'],
    ]
    meta_min = upload_handlers.parse_csv_metadata_rows(rows_minimal)
    assert meta_min.track_configuration is None
    assert meta_min.origin is None


def test_track_origin_to_gps_conversion() -> None:
    # rFactor: +Z is North, +X is East
    origin_rf = rfactor.RFactorTrackOrigin(lat=45.0, lon=9.0, heading=0.0)
    lat_n, lon_n = origin_rf.to_gps(x=0.0, z=1000.0)
    assert lat_n > 45.0
    assert abs(lon_n - 9.0) < 1e-6

    lat_e, lon_e = origin_rf.to_gps(x=1000.0, z=0.0)
    assert abs(lat_e - 45.0) < 1e-6
    assert lon_e > 9.0

    # Assetto Corsa: -Z is North (+Z is South), +X is East
    origin_ace = assetto_corsa.AssettoCorsaTrackOrigin(lat=45.0, lon=9.0, heading=0.0)
    lat_ace_n, lon_ace_n = origin_ace.to_gps(x=0.0, z=-1000.0)
    assert lat_ace_n > 45.0
    assert abs(lon_ace_n - 9.0) < 1e-6

    lat_ace_s, lon_ace_s = origin_ace.to_gps(x=0.0, z=1000.0)
    assert lat_ace_s < 45.0
    assert abs(lon_ace_s - 9.0) < 1e-6


def test_process_telemetry_derivative_data_with_track_origin() -> None:
    session_info = upload_handlers.CSVSessionMetadata(
        driver_name='Driver A',
        track_name='Monza',
        league='acevo',
        class_name='f1',
        session_name='Practice',
        session_start_datetime=datetime.datetime(2026, 10, 22, 8, 56, 35),
        track_configuration='GP',
        origin=assetto_corsa.AssettoCorsaTrackOrigin(lat=45.61389, lon=9.28624, heading=0.0),
    )
    records = [
        {'Time': '2026-10-22T08:56:35.000Z', 'x': '100.0', 'z': '200.0', 'Speed': '50.0'},
        {'Time': '2026-10-22T08:56:35.100Z', 'x': '105.0', 'z': '210.0', 'Speed': '52.0'},
    ]
    with patch('upload_handlers.db.get_track', return_value={}):
        df_telemetry, metadata_json, _ = upload_handlers.process_telemetry_derivative_data(
            records, session_info, '/dummy/dir'
        )

        assert metadata_json.get('track_configuration') == 'GP'
        assert metadata_json.get('track_origin_lat') == 45.61389
        assert metadata_json.get('track_origin_lon') == 9.28624
        assert metadata_json.get('track_origin_heading') == 0.0

        assert df_telemetry['Speed'].iloc[0] == '50.00000'
        assert df_telemetry['Speed'].iloc[1] == '52.00000'

        lat_0 = float(df_telemetry['Latitude'].iloc[0])
        lon_0 = float(df_telemetry['Longitude'].iloc[0])
        assert lat_0 < 45.61389
        assert lon_0 > 9.28624


def test_create_track_origin() -> None:
    # None coordinates return None
    assert upload_handlers.create_track_origin('acevo', 'Monza', None, None) is None
    assert upload_handlers.create_track_origin('kartsim', 'Buckmore Park', 51.3, None) is None

    # acevo with known track includes corrections
    origin_ace = upload_handlers.create_track_origin('acevo', 'Monza', 45.61389, 9.28624, 0.0)
    assert isinstance(origin_ace, assetto_corsa.AssettoCorsaTrackOrigin)
    assert origin_ace.correction == assetto_corsa.get_track_origin('Monza').correction

    # ac with known track includes corrections
    origin_ac = upload_handlers.create_track_origin('ac', 'Monza', 45.61389, 9.28624, 0.0)
    assert isinstance(origin_ac, assetto_corsa.AssettoCorsaTrackOrigin)
    assert origin_ac.correction == assetto_corsa.get_track_origin('Monza').correction

    # acevo/ac with unknown track raises NotFound (404)
    with pytest.raises(NotFound) as exc_info:
        upload_handlers.create_track_origin('acevo', 'Unknown Track', 45.61389, 9.28624, 0.0)
    assert "Unknown track: 'Unknown Track'" in str(exc_info.value)
    with pytest.raises(NotFound) as exc_info:
        upload_handlers.create_track_origin('ac', 'Unknown Track', 45.61389, 9.28624, 0.0)
    assert "Unknown track: 'Unknown Track'" in str(exc_info.value)

    # other leagues create RFactorTrackOrigin
    origin_rf = upload_handlers.create_track_origin('kartsim', 'Buckmore Park', 51.34, 0.50, 1.5)
    assert isinstance(origin_rf, rfactor.RFactorTrackOrigin)
    assert origin_rf.lat == 51.34
    assert origin_rf.lon == 0.50
    assert origin_rf.heading == 1.5


def test_process_telemetry_derivative_data_unknown_track_raises_not_found() -> None:
    session_info = upload_handlers.CSVSessionMetadata(
        driver_name='Driver A',
        track_name='Unknown Track',
        league='acevo',
        class_name='f1',
        session_name='Practice',
        session_start_datetime=datetime.datetime(2026, 10, 22, 8, 56, 35),
    )
    records = [
        {'Time': '2026-10-22T08:56:35.000Z', 'x': '100.0', 'z': '200.0', 'Speed': '50.0'},
    ]
    with patch('upload_handlers.db.get_track', return_value={}):
        with pytest.raises(NotFound) as exc_info:
            upload_handlers.process_telemetry_derivative_data(records, session_info, '/dummy/dir')
        assert "Unknown track: 'Unknown Track'" in str(exc_info.value)

        session_info_ac = upload_handlers.CSVSessionMetadata(
            driver_name='Driver A',
            track_name='Unknown Track',
            league='ac',
            class_name='f1',
            session_name='Practice',
            session_start_datetime=datetime.datetime(2026, 10, 22, 8, 56, 35),
        )
        with pytest.raises(NotFound) as exc_info:
            upload_handlers.process_telemetry_derivative_data(records, session_info_ac, '/dummy/dir')
        assert "Unknown track: 'Unknown Track'" in str(exc_info.value)


def test_stream_upload_preserves_track_origin_headers(tmp_path: Path) -> None:
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['*']
            },
            'see_telemetry': True
        }
    }
    client = app.app.test_client()
    temp_data_dir = str(tmp_path)

    csv_data = (
        'Format,RaceTools CSV\n'
        'Track name,Monza\n'
        'Track configuration,GP\n'
        'Date,2026-10-22\n'
        'Time,08:56:35\n'
        'Driver name,Driver A\n'
        'League,acevo\n'
        'Class,Ferrari SF25\n'
        'Session,Practice\n'
        'Track Origin Latitude,45.61389\n'
        'Track Origin Longitude,9.28624\n'
        'Track Origin Heading,180.0\n'
        '\n'
        'Time,x,z,Speed\n'
        '2026-10-22T08:56:35.000Z,10.0,20.0,15.0\n'
        '2026-10-22T08:56:35.100Z,12.0,22.0,16.0\n'
    )

    with (patch('auth.load_keys', return_value=mock_keys),
          patch('upload_handlers.DATA_DIR', temp_data_dir),
          patch('upload_handlers.db.load', return_value=pd.DataFrame()),
          patch('upload_handlers.db.get_track', return_value={}),
          patch('upload_handlers.populate_db.populate_single_session', return_value='session_acevo')):

        response = client.post(
            '/api/upload/stream',
            data=csv_data,
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 200

        meeting_dir = tmp_path / 'acevo' / 'f1' / '2026_10_22_monza'
        telemetry_dir = meeting_dir / 'telemetry'
        assert list(telemetry_dir.glob('*.csv')) == []
        stems = telemetry_store.list_driver_stems(str(telemetry_dir))
        assert len(stems) == 1

        content = telemetry_store.export_session_csv(str(telemetry_dir), stems[0])
        assert content is not None
        assert 'Track configuration,GP' in content
        assert 'Track Origin Latitude,45.61389' in content
        assert 'Track Origin Longitude,9.28624' in content
        assert 'Track Origin Heading,180.0' in content

        # Check that Latitude and Longitude columns were computed in the telemetry rows
        lines = content.splitlines()
        header_idx = -1
        for i, l in enumerate(lines):
            if 'Latitude' in l and 'Longitude' in l:
                header_idx = i
                break
        assert header_idx != -1
        cols = lines[header_idx].split(',')
        lat_idx = cols.index('Latitude')
        lon_idx = cols.index('Longitude')
        data_row = lines[header_idx + 1].split(',')
        assert data_row[lat_idx] != ''
        assert data_row[lon_idx] != ''

        meta_files = list(meeting_dir.glob('*_metadata.json'))
        assert len(meta_files) == 1
        with open(meta_files[0], 'r', encoding='utf-8') as f:
            meta_json = json.load(f)
        assert meta_json.get('track_configuration') == 'GP'
        assert meta_json.get('track_origin_lat') == 45.61389
        assert meta_json.get('track_origin_lon') == 9.28624
        assert meta_json.get('track_origin_heading') == 180.0


def test_resolve_track() -> None:
    # 1. No configuration: looks up track_name
    with patch('upload_handlers.db.get_track', return_value={'track_name': 'Monza'}) as mock_get_track:
        info, resolved = upload_handlers.resolve_track('Monza')
        assert resolved == 'Monza'
        assert info == {'track_name': 'Monza'}
        mock_get_track.assert_called_once_with('Monza')

    # 2. With configuration: looks up "track_name track_configuration"
    with patch('upload_handlers.db.get_track', return_value={'track_name': 'Monza GP'}) as mock_get_track:
        info, resolved = upload_handlers.resolve_track('Monza', 'GP')
        assert resolved == 'Monza GP'
        assert info == {'track_name': 'Monza GP'}
        mock_get_track.assert_called_once_with('Monza GP')

    # 3. With configuration: full name not found, falls back to base name
    def mock_lookup(name: str) -> dict | None:
        if name == 'Monza':
            return {'track_name': 'Monza'}
        return None

    with patch('upload_handlers.db.get_track', side_effect=mock_lookup) as mock_get_track:
        info, resolved = upload_handlers.resolve_track('Monza', 'UnknownConfig')
        assert resolved == 'Monza'
        assert info == {'track_name': 'Monza'}
        assert [c[0][0] for c in mock_get_track.call_args_list] == ['Monza UnknownConfig', 'Monza']

    # 4. Neither found: returns None and original track name
    with patch('upload_handlers.db.get_track', return_value=None):
        info, resolved = upload_handlers.resolve_track('UnknownTrack', 'GP')
        assert info is None
        assert resolved == 'UnknownTrack'


def test_upload_streamed_csv_resolves_track_with_configuration(tmp_path: Path) -> None:
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['*']
            },
            'see_telemetry': True
        }
    }
    client = app.app.test_client()
    temp_data_dir = str(tmp_path)

    csv_data = (
        'Format,RaceTools CSV\n'
        'Track name,Monza\n'
        'Track configuration,GP\n'
        'Date,2026-10-22\n'
        'Time,08:56:35\n'
        'Driver name,Driver A\n'
        'League,acevo\n'
        'Class,Ferrari SF25\n'
        'Session,Practice\n'
        'Track Origin Latitude,45.61389\n'
        'Track Origin Longitude,9.28624\n'
        'Track Origin Heading,180.0\n'
        '\n'
        'Time,x,z,Speed\n'
        '2026-10-22T08:56:35.000Z,10.0,20.0,15.0\n'
    )

    def mock_get_track(name: str) -> dict | None:
        if name == 'Monza GP':
            return {'track_name': 'Monza GP Circuit'}
        return None

    with (patch('auth.load_keys', return_value=mock_keys),
          patch('upload_handlers.DATA_DIR', temp_data_dir),
          patch('upload_handlers.db.load', return_value=pd.DataFrame()),
          patch('upload_handlers.db.get_track', side_effect=mock_get_track),
          patch('upload_handlers.populate_db.populate_single_session', return_value='session_acevo')):

        response = client.post(
            '/api/upload/stream',
            data=csv_data,
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert response.status_code == 200

        meeting_dir = tmp_path / 'acevo' / 'f1' / '2026_10_22_monza_gp_circuit'
        assert meeting_dir.exists()


def test_compute_gyro_rear_slip_angle_straight() -> None:
    records = [
        {'Time': f'2026-05-10T14:30:0{i:02d}.000Z', 'Yaw Rate': '0.0', 'GForceLat': '0.0'}
        for i in range(10)
    ]
    course = np.full(10, 90.0)
    speeds = np.full(10, 10.0)
    dist = 1.5

    heading, slip_rear = upload_handlers.compute_gyro_rear_slip_angle(records, course, speeds, dist)
    assert len(heading) == 10
    assert len(slip_rear) == 10
    # On a straight, heading matches course (90°) and slip angle is 0.0
    for h in heading:
        assert abs(h - 90.0) < 1e-4
    for s in slip_rear:
        assert abs(s) < 1e-4


def test_compute_gyro_rear_slip_angle_cornering_lever_arm() -> None:
    # Test that lever arm correction subtracts camera lateral swing
    # Pure roll on circle of radius 10m at 10 m/s:
    # Omega_z = 1 rad/s = 57.2958 deg/s (CW, right turn)
    # GoPro Yaw Rate = -57.2958 deg/s
    # Camera at L=1.0m ahead moves at angle atan(1/10) = 0.09967 rad = 5.71 deg to the right of heading
    # With lever arm L=1.0, slip angle at rear axle should be ~0 deg
    # With lever arm L=0.0, slip angle remains ~5.71 deg
    heading_ref = 90.0
    omega_deg = 57.2958
    cam_angle = math.degrees(math.atan2(1.0, 10.0))  # ~5.71°

    # Point 0 is on a straight to anchor initial heading to heading_ref
    records = [{'Time': '2026-05-10T14:30:00.000Z', 'Yaw Rate': '0.0', 'GForceLat': '0.0'}]
    course_list = [heading_ref]

    for i in range(1, 10):
        records.append({
            'Time': f'2026-05-10T14:30:00.{i}00Z',
            'Yaw Rate': str(-omega_deg),
            'GForceLat': '1.0',
        })
        curr_heading = heading_ref + omega_deg * (i * 0.1)
        course_list.append(curr_heading + cam_angle)

    course = np.array(course_list)
    speeds = np.full(10, 10.0)

    # With L = 1.0 m, lever arm eliminates the false slip angle
    _, slip_with_lever = upload_handlers.compute_gyro_rear_slip_angle(
        records, course, speeds, distance_to_rear_axle=1.0
    )
    # With L = 0.0 m, false slip angle of ~5.71° remains
    _, slip_no_lever = upload_handlers.compute_gyro_rear_slip_angle(
        records, course, speeds, distance_to_rear_axle=0.0
    )

    assert abs(slip_with_lever[-1]) < 0.1
    assert abs(slip_no_lever[-1] - cam_angle) < 0.1


def test_process_telemetry_derivative_data_gyro_slip_angle() -> None:
    records = [
        {
            'Time': f'2026-05-10T14:30:00.{i}00Z',
            'Latitude': f'54.{i}',
            'Longitude': '-3.123',
            'Speed': '10.0',
            'Yaw Rate': '15.0',
            'GForceLat': '0.5',
        }
        for i in range(10)
    ]
    meta = CSVSessionMetadata(
        track_name='Rowrah',
        session_start_datetime=datetime.datetime(2026, 5, 10, 14, 30),
        driver_name='Driver A',
        league='club100',
        class_name='cadet',
        session_name='Practice',
        distance_to_rear_axle=1.5,
    )

    with patch('upload_handlers.db.get_track', return_value={}):
        df_telemetry, _, _ = upload_handlers.process_telemetry_derivative_data(records, meta, '/tmp')

    assert 'Slip Angle Rear' in df_telemetry.columns
    assert 'Kart Heading' in df_telemetry.columns
    assert 'Yaw' in df_telemetry.columns
    # Check that it's populated and not empty
    assert df_telemetry.iloc[-1]['Slip Angle Rear'] != ''


def test_process_telemetry_derivative_data_no_distance_skips_slip_angle() -> None:
    # When distance_to_rear_axle is None, slip angle calculation must be skipped
    records = [
        {
            'Time': f'2026-05-10T14:30:00.{i}00Z',
            'Latitude': f'54.{i}',
            'Longitude': '-3.123',
            'Speed': '10.0',
            'Yaw Rate': '15.0',
        }
        for i in range(5)
    ]
    meta = CSVSessionMetadata(
        track_name='Rowrah',
        session_start_datetime=datetime.datetime(2026, 5, 10, 14, 30),
        driver_name='Driver A',
        league='club100',
        class_name='cadet',
        session_name='Practice',
        distance_to_rear_axle=None,
    )

    with patch('upload_handlers.db.get_track', return_value={}):
        df_telemetry, _, _ = upload_handlers.process_telemetry_derivative_data(records, meta, '/tmp')

    # Slip Angle Rear should NOT be computed
    assert 'Slip Angle Rear' not in df_telemetry.columns or (df_telemetry['Slip Angle Rear'] == '').all()


def test_process_telemetry_derivative_data_kartsim_quats_unaffected() -> None:
    # When quaternions are present (KartSim), gyro slip angle must be bypassed
    records = [
        {
            'Time': f'2026-05-10T14:30:00.{i}00Z',
            'Latitude': '54.123',
            'Longitude': '-3.123',
            'Speed': '10.0',
            'Ori Quat X': '0.0',
            'Ori Quat Y': '0.0',
            'Ori Quat Z': '0.0',
            'Ori Quat W': '1.0',
            'Yaw Rate': '50.0',  # Gyro channel also present
        }
        for i in range(5)
    ]
    meta = CSVSessionMetadata(
        track_name='Rowrah',
        session_start_datetime=datetime.datetime(2026, 5, 10, 14, 30),
        driver_name='Driver A',
        league='kartsim',
        class_name='cadet',
        session_name='Practice',
        distance_to_rear_axle=1.5,
    )

    with patch('upload_handlers.db.get_track', return_value={}):
        df_telemetry, _, _ = upload_handlers.process_telemetry_derivative_data(records, meta, '/tmp')

    # Should have run quat_to_yaw path, not gyro integration
    assert 'Ori Quat X' in df_telemetry.columns
    assert 'Slip Angle Rear' in df_telemetry.columns

    # Local Ori Quat X/Y/Z/W (Game NED + FRD) rotates to geodetic Ori Quat using origin alignment
    local_records = [
        {
            'Time': f'2026-05-10T14:30:00.{i}00Z',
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
    meta_local = CSVSessionMetadata(
        track_name='Buckmore Park',
        session_start_datetime=datetime.datetime(2026, 5, 10, 14, 30),
        driver_name='Driver A',
        league='kartsim',
        class_name='cadet',
        session_name='Practice',
        origin=rfactor.get_track_origin('Buckmore Park'),
    )
    with patch('upload_handlers.db.get_track', return_value={}):
        df_local, _, _ = upload_handlers.process_telemetry_derivative_data(local_records, meta_local, '/tmp')
    assert float(df_local['Kart Heading'].iloc[0]) == pytest.approx(2.0, abs=0.05)
    assert 'Ori Quat Z' in df_local.columns


def test_process_telemetry_derivative_data_existing_raw_slip_unaffected() -> None:
    # When Slip Angle Rear is already in input, do not overwrite it with gyro calculation
    records = [
        {
            'Time': f'2026-05-10T14:30:00.{i}00Z',
            'Latitude': '54.123',
            'Longitude': '-3.123',
            'Speed': '10.0',
            'Yaw Rate': '50.0',
            'Slip Angle Rear': '99.50',
        }
        for i in range(5)
    ]
    meta = CSVSessionMetadata(
        track_name='Rowrah',
        session_start_datetime=datetime.datetime(2026, 5, 10, 14, 30),
        driver_name='Driver A',
        league='club100',
        class_name='cadet',
        session_name='Practice',
        distance_to_rear_axle=1.5,
    )

    with patch('upload_handlers.db.get_track', return_value={}):
        df_telemetry, _, _ = upload_handlers.process_telemetry_derivative_data(records, meta, '/tmp')
    assert df_telemetry.iloc[0]['Slip Angle Rear'] == '99.50'


def test_compute_gyro_rear_slip_angle_missing_data() -> None:
    # Test handling when gyro data is missing/NaN on some points
    records = [
        {'Time': '2026-05-10T14:30:00.000Z', 'Yaw Rate': '0.0', 'GForceLat': '0.0'},
        {'Time': '2026-05-10T14:30:00.100Z', 'Yaw Rate': '10.0', 'GForceLat': '0.2'},
        {'Time': '2026-05-10T14:30:00.200Z', 'Yaw Rate': '', 'GForceLat': '0.2'},  # missing
        {'Time': '2026-05-10T14:30:00.300Z', 'Yaw Rate': 'nan', 'GForceLat': '0.2'},  # NaN string
        {'Time': '2026-05-10T14:30:00.400Z', 'Yaw Rate': '12.0', 'GForceLat': '0.2'},  # resumed
    ]
    course = np.full(5, 90.0)
    speeds = np.full(5, 10.0)

    heading, slip_rear = upload_handlers.compute_gyro_rear_slip_angle(
        records, course, speeds, distance_to_rear_axle=1.0
    )
    assert not np.isnan(slip_rear[1])
    assert np.isnan(slip_rear[2])  # point 2 missing gyro -> NaN slip
    assert np.isnan(slip_rear[3])  # point 3 NaN gyro -> NaN slip
    assert not np.isnan(slip_rear[4])  # resumed


def test_process_telemetry_derivative_data_all_gyro_nan_skips_slip() -> None:
    # When all Yaw Rate values are NaN or empty, slip angle must not be calculated
    records = [
        {
            'Time': f'2026-05-10T14:30:00.{i}00Z',
            'Latitude': f'54.{i}',
            'Longitude': '-3.123',
            'Speed': '10.0',
            'Yaw Rate': 'nan',
        }
        for i in range(5)
    ]
    meta = CSVSessionMetadata(
        track_name='Rowrah',
        session_start_datetime=datetime.datetime(2026, 5, 10, 14, 30),
        driver_name='Driver A',
        league='club100',
        class_name='cadet',
        session_name='Practice',
        distance_to_rear_axle=1.5,
    )

    with patch('upload_handlers.db.get_track', return_value={}):
        df_telemetry, _, _ = upload_handlers.process_telemetry_derivative_data(records, meta, '/tmp')

    # Slip Angle Rear should not be computed (column absent or completely empty)
    assert 'Slip Angle Rear' not in df_telemetry.columns or (df_telemetry['Slip Angle Rear'] == '').all()


def test_process_telemetry_derivative_data_partial_gyro_nan() -> None:
    # When some points have NaN gyro, only valid points receive Slip Angle Rear
    records = [
        {
            'Time': '2026-05-10T14:30:00.000Z',
            'Latitude': '54.123',
            'Longitude': '-3.123',
            'Speed': '10.0',
            'Yaw Rate': '0.0',
            'GForceLat': '0.0',
        },
        {
            'Time': '2026-05-10T14:30:00.100Z',
            'Latitude': '54.124',
            'Longitude': '-3.123',
            'Speed': '10.0',
            'Yaw Rate': '15.0',
            'GForceLat': '0.5',
        },
        {
            'Time': '2026-05-10T14:30:00.200Z',
            'Latitude': '54.125',
            'Longitude': '-3.123',
            'Speed': '10.0',
            'Yaw Rate': 'nan',  # NaN gyro
            'GForceLat': '0.5',
        },
    ]
    meta = CSVSessionMetadata(
        track_name='Rowrah',
        session_start_datetime=datetime.datetime(2026, 5, 10, 14, 30),
        driver_name='Driver A',
        league='club100',
        class_name='cadet',
        session_name='Practice',
        distance_to_rear_axle=1.5,
    )

    with patch('upload_handlers.db.get_track', return_value={}):
        df_telemetry, _, _ = upload_handlers.process_telemetry_derivative_data(records, meta, '/tmp')

    assert df_telemetry.iloc[1]['Slip Angle Rear'] != ''
    assert df_telemetry.iloc[2]['Slip Angle Rear'] == ''
    assert df_telemetry.iloc[2]['Yaw Rate'] == ''


def test_compute_gyro_forces_basic() -> None:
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
    speeds = np.full(10, 15.0)
    f_yf, f_yr, f_xf, f_xr = upload_handlers.compute_gyro_forces(records, speeds, 0.44)

    assert len(f_yf) == 10
    # In steady state yaw rate, front lateral force should be roughly W_f * 1.0 ≈ 0.423
    assert 0.35 < f_yf[5] < 0.50
    # Rear lateral force should be roughly W_r * 1.0 ≈ 0.577
    assert 0.50 < f_yr[5] < 0.65
    # Sum of front and rear lateral force should equal total lateral acceleration (1.0g)
    assert np.isclose(f_yf[5] + f_yr[5], 1.0, atol=1e-3)
    # Front longitudinal force should be retarding (-f_yf * sin(delta))
    assert f_xf[5] < 0.0
    # Sum of front and rear longitudinal force should equal total longitudinal acceleration (0.2g)
    assert np.isclose(f_xf[5] + f_xr[5], 0.2, atol=1e-3)


def test_process_telemetry_derivative_data_gyro_forces() -> None:
    records = [
        {
            'Time': f'2026-05-10T14:30:00.{i}00Z',
            'Latitude': f'54.{i}',
            'Longitude': '-3.123',
            'Speed': '15.0',
            'Yaw Rate': '12.0',
            'GForceLat': '0.8',
            'GForceLon': '0.1',
        }
        for i in range(10)
    ]
    meta = CSVSessionMetadata(
        track_name='Rowrah',
        session_start_datetime=datetime.datetime(2026, 5, 10, 14, 30),
        driver_name='Driver A',
        league='club100',
        class_name='cadet',
        session_name='Practice',
        distance_to_rear_axle=0.44,
    )

    with patch('upload_handlers.db.get_track', return_value={}):
        df_telemetry, _, _ = upload_handlers.process_telemetry_derivative_data(records, meta, '/tmp')

    assert 'Lat Force Front' in df_telemetry.columns
    assert 'Lat Force Rear' in df_telemetry.columns
    assert 'Long Force Front' in df_telemetry.columns
    assert 'Long Force Rear' in df_telemetry.columns

    # Verify values are populated and non-empty
    assert df_telemetry.iloc[-1]['Lat Force Front'] != ''
    assert df_telemetry.iloc[-1]['Lat Force Rear'] != ''
    assert df_telemetry.iloc[-1]['Long Force Front'] != ''
    assert df_telemetry.iloc[-1]['Long Force Rear'] != ''


def test_process_telemetry_derivative_data_no_gyro_skips_forces() -> None:
    records = [
        {
            'Time': f'2026-05-10T14:30:00.{i}00Z',
            'Latitude': f'54.{i}',
            'Longitude': '-3.123',
            'Speed': '15.0',
            'GForceLat': '0.8',
            'GForceLon': '0.1',
        }
        for i in range(5)
    ]
    meta = CSVSessionMetadata(
        track_name='Rowrah',
        session_start_datetime=datetime.datetime(2026, 5, 10, 14, 30),
        driver_name='Driver A',
        league='club100',
        class_name='cadet',
        session_name='Practice',
        distance_to_rear_axle=0.44,
    )

    with patch('upload_handlers.db.get_track', return_value={}):
        df_telemetry, _, _ = upload_handlers.process_telemetry_derivative_data(records, meta, '/tmp')

    # Force channels should NOT be computed/injected when gyro is absent
    assert 'Lat Force Front' not in df_telemetry.columns or (df_telemetry['Lat Force Front'] == '').all()


def test_process_telemetry_derivative_data_forces_partial_nan_gyro() -> None:
    records = [
        {
            'Time': '2026-05-10T14:30:00.000Z',
            'Latitude': '54.123',
            'Longitude': '-3.123',
            'Speed': '10.0',
            'Yaw Rate': '10.0',
            'GForceLat': '0.5',
            'GForceLon': '0.1',
        },
        {
            'Time': '2026-05-10T14:30:00.100Z',
            'Latitude': '54.124',
            'Longitude': '-3.123',
            'Speed': '10.0',
            'Yaw Rate': 'nan',
            'GForceLat': '0.5',
            'GForceLon': '0.1',
        },
    ]
    meta = CSVSessionMetadata(
        track_name='Rowrah',
        session_start_datetime=datetime.datetime(2026, 5, 10, 14, 30),
        driver_name='Driver A',
        league='club100',
        class_name='cadet',
        session_name='Practice',
        distance_to_rear_axle=0.44,
    )

    with patch('upload_handlers.db.get_track', return_value={}):
        df_telemetry, _, _ = upload_handlers.process_telemetry_derivative_data(records, meta, '/tmp')

    assert df_telemetry.iloc[0]['Lat Force Front'] != ''
    assert df_telemetry.iloc[1]['Lat Force Front'] == ''
    assert df_telemetry.iloc[1]['Long Force Rear'] == ''


def test_process_telemetry_derivative_data_gopro_dummy_columns_allows_slip_and_forces() -> None:
    # GoPro telemetry exported by RaceTools often contains dummy 0.00 for Lat Force FL and
    # partial/empty Slip Angle Rear. These should not block gyro slip angle or per-axle forces.
    records = [
        {
            'Time': f'2026-05-10T14:30:00.{i}00Z',
            'Latitude': f'54.{i}',
            'Longitude': '-3.123',
            'Speed': '15.0',
            'Yaw Rate': '12.0',
            'GForceLat': '0.8',
            'GForceLon': '0.1',
            'Lat Force FL': '0.00',
            'Lat Force FR': '0.00',
            'Slip Angle Rear': '0.00' if i == 0 else '',
        }
        for i in range(5)
    ]
    meta = CSVSessionMetadata(
        track_name='Rowrah',
        session_start_datetime=datetime.datetime(2026, 5, 10, 14, 30),
        driver_name='Driver A',
        league='club100',
        class_name='cadet',
        session_name='Practice',
        distance_to_rear_axle=1.5,
    )

    with patch('upload_handlers.db.get_track', return_value={}):
        df_telemetry, _, _ = upload_handlers.process_telemetry_derivative_data(records, meta, '/tmp')

    # All points should have Slip Angle Rear and per-axle forces computed
    for i in range(5):
        assert df_telemetry.iloc[i]['Slip Angle Rear'] != ''
        assert df_telemetry.iloc[i]['Lat Force Front'] != ''
        assert df_telemetry.iloc[i]['Lat Force Rear'] != ''


def test_process_telemetry_derivative_data_kartsim_per_wheel_forces_blocks_per_axle_forces() -> None:
    # KartSim physics engine provides real per-wheel forces (e.g. Lat Force FL = 30.0).
    # Per-axle forces must NOT be computed for KartSim.
    records = [
        {
            'Time': f'2026-05-10T14:30:00.{i}00Z',
            'Latitude': f'54.{i}',
            'Longitude': '-3.123',
            'Speed': '15.0',
            'Yaw Rate': '12.0',
            'GForceLat': '0.8',
            'GForceLon': '0.1',
            'Lat Force FL': '30.5',
            'Lat Force FR': '-20.2',
        }
        for i in range(5)
    ]
    meta = CSVSessionMetadata(
        track_name='Rowrah',
        session_start_datetime=datetime.datetime(2026, 5, 10, 14, 30),
        driver_name='Driver A',
        league='kartsim',
        class_name='cadet',
        session_name='Practice',
        distance_to_rear_axle=1.5,
    )

    with patch('upload_handlers.db.get_track', return_value={}):
        df_telemetry, _, _ = upload_handlers.process_telemetry_derivative_data(records, meta, '/tmp')

    # Per-axle forces should NOT be computed
    assert 'Lat Force Front' not in df_telemetry.columns or (df_telemetry['Lat Force Front'] == '').all()


def test_coordinate_reference_and_bounds() -> None:
    # 1. Test with track centerline
    track_data = {
        'center_line': [
            {'lat': 54.551, 'lon': -3.442, 'dist': 0.0},
            {'lat': 54.552, 'lon': -3.443, 'dist': 100.0}
        ]
    }
    ref_lat, ref_lon, max_dist = upload_handlers.get_track_coordinate_reference(track_data, [], [])
    assert ref_lat is not None and ref_lon is not None
    assert math.isclose(ref_lat, 54.5515, rel_tol=1e-4)
    assert math.isclose(ref_lon, -3.4425, rel_tol=1e-4)
    assert max_dist == 5000.0

    # Within bounds (nearby)
    assert upload_handlers.is_coordinate_within_bounds(54.551, -3.442, ref_lat, ref_lon, max_dist)
    # Outside bounds (North Pole / overseas)
    assert not upload_handlers.is_coordinate_within_bounds(83.7, 73.2, ref_lat, ref_lon, max_dist)
    assert not upload_handlers.is_coordinate_within_bounds(0.0, 0.0, ref_lat, ref_lon, max_dist)
    assert not upload_handlers.is_coordinate_within_bounds(float('nan'), -3.442, ref_lat, ref_lon, max_dist)

    # 2. Test fallback to median when track_data has no coordinates
    lats = [54.551, 54.552, 54.553, 83.7]
    lons = [-3.442, -3.443, -3.441, 73.2]
    ref_lat_med, ref_lon_med, max_dist_med = upload_handlers.get_track_coordinate_reference({}, lats, lons)
    assert ref_lat_med is not None and ref_lon_med is not None
    assert math.isclose(ref_lat_med, 54.552, rel_tol=1e-3)
    assert math.isclose(ref_lon_med, -3.442, rel_tol=1e-3)
    assert upload_handlers.is_coordinate_within_bounds(54.551, -3.442, ref_lat_med, ref_lon_med, max_dist_med)
    assert not upload_handlers.is_coordinate_within_bounds(83.7, 73.2, ref_lat_med, ref_lon_med, max_dist_med)


def test_process_telemetry_derivative_data_filters_outlier_coordinates() -> None:
    records = [
        {
            'Time': f'2026-05-10T14:30:0{i}.000Z',
            'Latitude': '83.779642' if i == 0 else f'{54.551 + i * 0.0001:.6f}',
            'Longitude': '73.235724' if i == 0 else f'{-3.442 + i * 0.0001:.6f}',
            'Speed': '10.0',
            'Lap': '1',
        }
        for i in range(5)
    ]
    meta = CSVSessionMetadata(
        track_name='Rowrah',
        session_start_datetime=datetime.datetime(2026, 5, 10, 14, 30),
        driver_name='Driver A',
        league='test_league',
        class_name='cadet',
        session_name='Practice',
    )
    track_data = {
        'center_line': [
            {'lat': 54.551, 'lon': -3.442, 'dist': 0.0},
            {'lat': 54.552, 'lon': -3.443, 'dist': 100.0}
        ]
    }
    with patch('upload_handlers.db.get_track', return_value=track_data):
        df_telemetry, _, _ = upload_handlers.process_telemetry_derivative_data(records, meta, '/tmp')

    # The first row with outlier coords (83.7, 73.2) should have blank Latitude and Longitude
    assert df_telemetry['Latitude'].iloc[0] == ''
    assert df_telemetry['Longitude'].iloc[0] == ''
    # Remaining rows should have valid coordinates
    assert df_telemetry['Latitude'].iloc[1] != ''
    assert df_telemetry['Longitude'].iloc[1] != ''


def test_files_upload_supersedes_stale_partial_session(tmp_path: Any) -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['*']
            }
        }
    }

    # Setup temporary directory for meeting files
    meeting_dir = tmp_path / 'kartsim' / 'cadet' / '2026_05_10_rowrah'
    meeting_dir.mkdir(parents=True, exist_ok=True)

    old_csv = meeting_dir / '14_01_practice.csv'
    old_meta = meeting_dir / '14_01_practice_metadata.json'
    old_csv.write_text('old results')
    old_meta.write_text(json.dumps({'session_name': 'Practice'}))

    deleted_sessions: list[str] = []

    class DummyCursor:
        def execute(self, query: str, params: Any = None) -> None:
            if 'DELETE FROM sessions' in query and params:
                deleted_sessions.append(params[0])

        def fetchall(self) -> list[tuple[str]]:
            # Return old session_id when queried
            return [('2026_05_10_rowrah_14_01_practice',)]

        def fetchone(self) -> None:
            return None

        def __enter__(self) -> 'DummyCursor':
            return self

        def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
            pass

    class DummyConn:
        def cursor(self) -> DummyCursor:
            return DummyCursor()

        def commit(self) -> None:
            pass

        def rollback(self) -> None:
            pass

    dummy_conn = DummyConn()

    with (patch('auth.load_keys', return_value=mock_keys),
          patch('upload_handlers.DATA_DIR', str(tmp_path)),
          patch.object(upload_handlers.db.__class__, 'conn', new_callable=PropertyMock, return_value=dummy_conn),
          patch('upload_handlers.db.load', return_value=pd.DataFrame()),
          patch('upload_handlers.populate_db.populate_single_session', return_value='2026_05_10_rowrah_14_02_practice'),
          patch('upload_handlers.invalidate_plot_cache') as mock_invalidate):

        metadata = {
            'league': 'kartsim',
            'class_name': 'cadet',
            'track_name': 'Rowrah',
            'session_name': 'Practice',
            'session_start_datetime': '2026-05-10 14:02',
            'alphatiming_url': 'https://www.alpharacehub.com/club100/e/422748/s/878863/result',
        }
        results_csv = 'Pos,Positions Gained,No,Name,Laps,Time\n1,0,10,Driver A,5,5:00.000\n'
        data = {
            'metadata': (io.BytesIO(json.dumps(metadata).encode('utf-8')), 'metadata.json'),
            'results': (io.BytesIO(results_csv.encode('utf-8')), 'results.csv'),
        }

        resp = client.post(
            '/api/upload/files',
            data=data,
            content_type='multipart/form-data',
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert resp.status_code == 200

        # Verify old files on disk were deleted
        assert not old_csv.exists()
        assert not old_meta.exists()

        # Verify old session was deleted in DB
        assert '2026_05_10_rowrah_14_01_practice' in deleted_sessions

        # Verify plot cache was invalidated for old session
        mock_invalidate.assert_any_call(['2026_05_10_rowrah_14_01_practice', '14_01_practice'])


def test_streaming_byte_reader_methods() -> None:
    raw_data = b'ABCDEFGHIJ0123456789'
    reader = StreamingByteReader(io.BytesIO(raw_data))

    # Peek does not consume
    assert reader.peek(4) == b'ABCD'
    assert reader.peek(4) == b'ABCD'
    assert reader.peek(10) == b'ABCDEFGHIJ'

    # Read exact consumes
    assert reader.read_exact(4) == b'ABCD'
    assert reader.peek(4) == b'EFGH'
    assert reader.read_exact(6) == b'EFGHIJ'
    assert reader.read_exact(10) == b'0123456789'

    # Clean EOF returns empty bytes
    assert reader.read_exact(5) == b''
    assert reader.peek(5) == b''

    # Test read_chunk and read_chunks
    chunk1 = encode_brt1_chunk(0x01, b'BRT1')
    chunk2 = encode_brt1_chunk(0x02, b'{}')
    chunk_reader = StreamingByteReader(io.BytesIO(chunk1 + chunk2))
    assert chunk_reader.read_chunk() == (0x01, b'BRT1')
    assert chunk_reader.read_chunk() == (0x02, b'{}')
    assert chunk_reader.read_chunk() is None

    chunks_list = list(StreamingByteReader(io.BytesIO(chunk1 + chunk2)).read_chunks())
    assert chunks_list == [(0x01, b'BRT1'), (0x02, b'{}')]

    # Truncated chunk header
    with pytest.raises(BadRequest, match='Truncated BRT1 chunk header'):
        StreamingByteReader(io.BytesIO(b'\x04\x00')).read_chunk()

    # Truncated chunk payload
    with pytest.raises(BadRequest, match='Truncated BRT1 chunk payload'):
        StreamingByteReader(io.BytesIO(b'\x05\x00\x01AB')).read_chunk()


def encode_brt1_chunk(chunk_type: int, payload: bytes) -> bytes:
    """Test helper: pack a single chunk with BRT1 framing."""
    return struct.pack('<HB', len(payload), chunk_type) + payload


def encode_brt1_stream(
    metadata: dict[str, Any],
    channels: list[dict[str, Any]],
    records: list[dict[str, Any]],
) -> bytes:
    """Test helper: encode metadata, channels, and records into a BRT1 binary payload."""
    buf = bytearray()
    buf.extend(encode_brt1_chunk(0x01, b'BRT1'))
    meta_payload = json.dumps({'metadata': metadata, 'channels': channels}).encode('utf-8')
    buf.extend(encode_brt1_chunk(0x02, meta_payload))

    if not records:
        return bytes(buf)

    M = len(channels)
    channel_names = [c['name'] for c in channels]
    scales = [float(c['scale']) for c in channels]

    def get_record_val(r: dict[str, Any], col_name: str) -> float:
        v = r.get(col_name)
        if v is None:
            return math.nan
        return float(v)

    first_vals = [get_record_val(records[0], name) for name in channel_names]
    buf.extend(encode_brt1_chunk(0x03, struct.pack(f'<{M}d', *first_vals)))
    prev_values = list(first_vals)

    for i in range(1, len(records)):
        r = records[i]
        curr_vals = [get_record_val(r, name) for name in channel_names]

        need_keyframe = any(
            math.isnan(prev_values[j]) and not math.isnan(curr_vals[j])
            for j in range(M)
        )

        if need_keyframe:
            buf.extend(encode_brt1_chunk(0x03, struct.pack(f'<{M}d', *curr_vals)))
            prev_values = list(curr_vals)
        else:
            deltas = []
            for j in range(M):
                c_val = curr_vals[j]
                p_val = prev_values[j]
                if math.isnan(c_val):
                    deltas.append(-32768)
                else:
                    if math.isnan(p_val):
                        d = int(round(c_val / scales[j]))
                    else:
                        d = int(round((c_val - p_val) / scales[j]))
                    d = max(-32767, min(32767, d))
                    deltas.append(d)
                    curr_vals[j] = (0.0 if math.isnan(p_val) else p_val) + d * scales[j]
            buf.extend(encode_brt1_chunk(0x04, struct.pack(f'<{M}h', *deltas)))
            prev_values = list(curr_vals)

    return bytes(buf)


def test_brt1_encode_and_parse_json_metadata() -> None:
    meta_dict = {
        'Track name': 'Rowrah',
        'Date': '2026-05-10',
        'Time': '14:30:00',
        'Driver name': 'Driver A',
        'League': 'kartsim',
        'Class': 'cadet',
        'Session': 'Practice',
        'kart_number': '12',
        'Distance to rear axle': 1.5,
        'Conditions': 'Dry',
        'Temperature': '18.0',
        'Weather': 'Sunny',
        'Session ID': 'practice_1'
    }
    parsed = parse_json_metadata(meta_dict)
    assert parsed.track_name == 'Rowrah'
    assert parsed.driver_name == 'Driver A'
    assert parsed.session_id == 'practice_1'
    assert parsed.distance_to_rear_axle == 1.5

    # Test that non-canonical field names (e.g. driver_name, class_name) are rejected
    with pytest.raises(BadRequest, match='Driver name is missing'):
        bad_meta = dict(meta_dict)
        del bad_meta['Driver name']
        bad_meta['driver_name'] = 'Driver A'
        parse_json_metadata(bad_meta)

    with pytest.raises(BadRequest, match='Class is missing'):
        bad_meta = dict(meta_dict)
        del bad_meta['Class']
        bad_meta['class_name'] = 'cadet'
        parse_json_metadata(bad_meta)

    # Test chunk encoding
    chunk = encode_brt1_chunk(0x01, b'BRT1')
    assert len(chunk) == 7
    assert chunk[:3] == b'\x04\x00\x01'
    assert chunk[3:] == b'BRT1'


def test_brt1_stream_upload_flow(tmp_path: Path) -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['kartsim']
            }
        }
    }

    meta = {
        'Track name': 'Rowrah',
        'Date': '2026-05-10',
        'Time': '14:30:00',
        'Driver name': 'Driver A',
        'League': 'kartsim',
        'Class': 'cadet',
        'Session': 'Practice',
        'Session ID': 'practice_brt1'
    }
    channels = [
        {'name': 'Time', 'scale': 0.001},
        {'name': 'Latitude', 'scale': 1e-7},
        {'name': 'Longitude', 'scale': 1e-7},
        {'name': 'Speed', 'scale': 0.01},
        {'name': 'Lap', 'scale': 1.0}
    ]
    records = [
        {'Time': 0.0, 'Latitude': 54.1230000, 'Longitude': -3.1230000, 'Speed': 10.0, 'Lap': 1},
        {'Time': 0.01, 'Latitude': 54.1230100, 'Longitude': -3.1230050, 'Speed': 10.2, 'Lap': 1},
        {'Time': 0.02, 'Latitude': 54.1230200, 'Longitude': -3.1230100, 'Speed': 10.5, 'Lap': 1}
    ]

    brt1_bytes = encode_brt1_stream(meta, channels, records)

    with patch('auth.load_keys', return_value=mock_keys):
        patch_path = 'upload_handlers.populate_db.populate_single_session'
        with patch(patch_path, return_value='session_brt1_123') as mock_populate:
            with patch('upload_handlers.db.get_track', return_value={}) as mock_get_track:
                response = client.post(
                    '/api/upload/stream',
                    data=brt1_bytes,
                    headers={
                        'X-API-Key': 'test_key',
                        'Content-Type': 'application/octet-stream'
                    },
                    environ_base={'REMOTE_ADDR': '192.168.1.100'}
                )
                assert response.status_code == 200
                assert response.get_json() == {
                    'message': 'Session completed and imported successfully.',
                    'session_id': 'session_brt1_123'
                }
                mock_populate.assert_called_once()
                mock_get_track.assert_called()


def test_brt1_stream_upload_compressed(tmp_path: Path) -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['kartsim']
            }
        }
    }

    meta = {
        'Track name': 'Rowrah',
        'Date': '2026-05-10',
        'Time': '14:30:00',
        'Driver name': 'Driver A',
        'League': 'kartsim',
        'Class': 'cadet',
        'Session': 'Practice'
    }
    channels = [
        {'name': 'Time', 'scale': 0.001},
        {'name': 'Latitude', 'scale': 1e-7},
        {'name': 'Longitude', 'scale': 1e-7},
        {'name': 'Speed', 'scale': 0.01},
        {'name': 'Lap', 'scale': 1.0}
    ]
    records = [
        {'Time': 0.0, 'Latitude': 54.123, 'Longitude': -3.123, 'Speed': 10.0, 'Lap': 1},
        {'Time': 0.01, 'Latitude': 54.12301, 'Longitude': -3.12301, 'Speed': 10.2, 'Lap': 1}
    ]

    brt1_bytes = encode_brt1_stream(meta, channels, records)

    # 1. Gzip compression
    gz_data = gzip.compress(brt1_bytes)
    with patch('auth.load_keys', return_value=mock_keys):
        patch_path = 'upload_handlers.populate_db.populate_single_session'
        with patch(patch_path, return_value='session_gz_123'):
            with patch('upload_handlers.db.get_track', return_value={}):
                response = client.post(
                    '/api/upload/stream',
                    data=gz_data,
                    headers={
                        'X-API-Key': 'test_key',
                        'Content-Encoding': 'gzip'
                    },
                    environ_base={'REMOTE_ADDR': '192.168.1.100'}
                )
                assert response.status_code == 200

    # 2. Brotli compression
    br_data = brotli.compress(brt1_bytes)
    with patch('auth.load_keys', return_value=mock_keys):
        patch_path = 'upload_handlers.populate_db.populate_single_session'
        with patch(patch_path, return_value='session_br_123'):
            with patch('upload_handlers.db.get_track', return_value={}):
                response = client.post(
                    '/api/upload/stream',
                    data=br_data,
                    headers={
                        'X-API-Key': 'test_key',
                        'Content-Encoding': 'br'
                    },
                    environ_base={'REMOTE_ADDR': '192.168.1.100'}
                )
                assert response.status_code == 200


def test_brt1_stream_upload_nan_and_keyframes(tmp_path: Path) -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['kartsim']
            }
        }
    }

    meta = {
        'Track name': 'Rowrah',
        'Date': '2026-05-10',
        'Time': '14:30:00',
        'Driver name': 'Driver A',
        'League': 'kartsim',
        'Class': 'cadet',
        'Session': 'Practice'
    }
    channels = [
        {'name': 'Time', 'scale': 0.001},
        {'name': 'Latitude', 'scale': 1e-7},
        {'name': 'Longitude', 'scale': 1e-7},
        {'name': 'Speed', 'scale': 0.01},
        {'name': 'Lap', 'scale': 1.0}
    ]
    records = [
        {'Time': 0.0, 'Latitude': 54.123, 'Longitude': -3.123, 'Speed': 10.0, 'Lap': 1},
        {'Time': 0.01, 'Latitude': math.nan, 'Longitude': math.nan, 'Speed': 10.2, 'Lap': 1},
        {'Time': 0.02, 'Latitude': 54.124, 'Longitude': -3.124, 'Speed': 10.5, 'Lap': 1}
    ]

    brt1_bytes = encode_brt1_stream(meta, channels, records)

    with patch('auth.load_keys', return_value=mock_keys):
        patch_path = 'upload_handlers.populate_db.populate_single_session'
        with patch(patch_path, return_value='session_kf_123'):
            with patch('upload_handlers.db.get_track', return_value={}):
                response = client.post(
                    '/api/upload/stream',
                    data=brt1_bytes,
                    headers={'X-API-Key': 'test_key'},
                    environ_base={'REMOTE_ADDR': '192.168.1.100'}
                )
                assert response.status_code == 200


def test_brt1_stream_upload_error_handling() -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['kartsim']
            }
        }
    }

    meta = {
        'Track name': 'Rowrah',
        'Date': '2026-05-10',
        'Time': '14:30:00',
        'Driver name': 'Driver A',
        'League': 'kartsim',
        'Class': 'cadet',
        'Session': 'Practice'
    }
    channels = [{'name': 'Time', 'scale': 0.001}, {'name': 'Speed', 'scale': 0.01}]

    with patch('auth.load_keys', return_value=mock_keys):
        # 1. Truncated magic chunk header
        res = client.post('/api/upload/stream', data=b'\x04\x00', headers={'X-API-Key': 'test_key'})
        assert res.status_code == 400

        # 2. Magic chunk followed immediately by EOF (missing metadata chunk)
        magic_only = encode_brt1_chunk(0x01, b'BRT1')
        res = client.post('/api/upload/stream', data=magic_only, headers={'X-API-Key': 'test_key'})
        assert res.status_code == 400

        # 3. Truncated metadata payload
        truncated_meta = magic_only + b'\x10\x00\x02{"bad":'
        res = client.post('/api/upload/stream', data=truncated_meta, headers={'X-API-Key': 'test_key'})
        assert res.status_code == 400

        # 4. Unknown chunk type
        meta_chunk = encode_brt1_chunk(
            0x02, json.dumps({'metadata': meta, 'channels': channels}).encode('utf-8')
        )
        unknown_chunk = b'\x02\x00\x77\x00\x00'  # Type 0x77
        res = client.post(
            '/api/upload/stream',
            data=magic_only + meta_chunk + unknown_chunk,
            headers={'X-API-Key': 'test_key'}
        )
        assert res.status_code == 400
        assert 'Unknown BRT1 chunk type' in res.get_json()['error']

        # 5. Forbidden driver
        forbidden_meta = dict(meta)
        forbidden_meta['Driver name'] = 'Forbidden Driver'
        forbidden_bytes = encode_brt1_stream(forbidden_meta, channels, [{'Time': 0.0, 'Speed': 10.0}])
        res = client.post('/api/upload/stream', data=forbidden_bytes, headers={'X-API-Key': 'test_key'})
        assert res.status_code == 403
        assert 'Forbidden: Upload for driver' in res.get_json()['error']


def test_brt1_stream_upload_with_eos(tmp_path: Path) -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['kartsim']
            }
        }
    }

    meta = {
        'Track name': 'Rowrah',
        'Date': '2026-05-10',
        'Time': '14:30:00',
        'Driver name': 'Driver A',
        'League': 'kartsim',
        'Class': 'cadet',
        'Session': 'Practice'
    }
    channels = [
        {'name': 'Time', 'scale': 0.001},
        {'name': 'Latitude', 'scale': 1e-7},
        {'name': 'Longitude', 'scale': 1e-7},
        {'name': 'Speed', 'scale': 0.01},
        {'name': 'Lap', 'scale': 1.0}
    ]
    records = [
        {'Time': 0.0, 'Latitude': 54.123, 'Longitude': -3.123, 'Speed': 10.0, 'Lap': 1},
        {'Time': 0.01, 'Latitude': 54.12301, 'Longitude': -3.12301, 'Speed': 10.2, 'Lap': 1}
    ]

    brt1_bytes = bytearray(encode_brt1_stream(meta, channels, records))
    # Append EOS (0xFF) chunk
    brt1_bytes.extend(encode_brt1_chunk(0xFF, b''))

    with patch('auth.load_keys', return_value=mock_keys):
        patch_path = 'upload_handlers.populate_db.populate_single_session'
        with patch(patch_path, return_value='session_eos_123') as mock_populate:
            with patch('upload_handlers.db.get_track', return_value={}):
                response = client.post(
                    '/api/upload/stream',
                    data=bytes(brt1_bytes),
                    headers={'X-API-Key': 'test_key'},
                    environ_base={'REMOTE_ADDR': '192.168.1.100'}
                )
                assert response.status_code == 200
                assert response.get_json() == {
                    'message': 'Session completed and imported successfully.',
                    'session_id': 'session_eos_123'
                }
                mock_populate.assert_called_once()


def test_merge_driver_summary(tmp_path: Path) -> None:
    summary_path = str(tmp_path / 'session.csv')

    base_cols = ['Pos', 'Positions Gained', 'No', 'Name', 'Laps', 'Time', '', 'Avg Speed', 'Gap', 'Best', 'On']

    # Driver A
    cols_a = base_cols + ['Lap 1', 'Lap 2']
    row_a = [['1', '0', '10', 'Driver A', '2', '', '', '', '', '54.000', '1', '54.000', '55.000']]
    df_a = pd.DataFrame(row_a, columns=cols_a)

    merged1 = merge_driver_summary(summary_path, df_a)
    assert len(merged1) == 1
    assert merged1['Pos'].iloc[0] == '1'
    assert merged1['Name'].iloc[0] == 'Driver A'
    assert merged1['Gap'].iloc[0] == ''
    assert 'Lap 2' in merged1.columns
    merged1.to_csv(summary_path, index=False)

    # Driver B (faster than Driver A, has 3 laps)
    cols_b = base_cols + ['Lap 1', 'Lap 2', 'Lap 3']
    row_b = [['1', '0', '12', 'Driver B', '3', '', '', '', '', '53.000', '2', '53.500', '53.000', '53.800']]
    df_b = pd.DataFrame(row_b, columns=cols_b)

    merged2 = merge_driver_summary(summary_path, df_b)
    assert len(merged2) == 2
    # Driver B is Pos 1
    assert merged2['Pos'].iloc[0] == '1'
    assert merged2['Name'].iloc[0] == 'Driver B'
    assert merged2['Gap'].iloc[0] == ''
    # Driver A is Pos 2
    assert merged2['Pos'].iloc[1] == '2'
    assert merged2['Name'].iloc[1] == 'Driver A'
    assert merged2['Gap'].iloc[1] == '+1.000'
    # Laps should go up to Lap 3
    assert 'Lap 3' in merged2.columns
    assert merged2['Lap 3'].iloc[0] == '53.800'
    assert merged2['Lap 3'].iloc[1] == ''
    merged2.to_csv(summary_path, index=False)

    # Driver A updates with a faster lap 52.500 on Lap 3
    row_a_up = [['1', '0', '10', 'Driver A', '3', '', '', '', '', '52.500', '3', '54.000', '55.000', '52.500']]
    df_a_updated = pd.DataFrame(row_a_up, columns=cols_b)

    merged3 = merge_driver_summary(summary_path, df_a_updated)
    assert len(merged3) == 2
    # Driver A is now Pos 1
    assert merged3['Pos'].iloc[0] == '1'
    assert merged3['Name'].iloc[0] == 'Driver A'
    assert merged3['Gap'].iloc[0] == ''
    assert merged3['Best'].iloc[0] == '52.500'
    # Driver B is now Pos 2
    assert merged3['Pos'].iloc[1] == '2'
    assert merged3['Name'].iloc[1] == 'Driver B'
    assert merged3['Gap'].iloc[1] == '+0.500'


def test_stream_upload_multi_driver_session(tmp_path: Path) -> None:
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['*'],
                'leagues': ['*']
            }
        }
    }
    temp_data_dir = str(tmp_path)
    meeting_dir = os.path.join(temp_data_dir, 'kartsim', 'cadet', '2026_05_10_rowrah')

    driver_a_csv = (
        'Track name,Rowrah\n'
        'Date,2026-05-10\n'
        'Time,14:30:00\n'
        'Driver name,Driver A\n'
        'League,kartsim\n'
        'Class,cadet\n'
        'Session,Practice\n'
        '\n'
        'Time,Latitude,Longitude,Speed,Lap\n'
        '2026-05-10T14:30:00.000Z,54.123,-3.123,10.0,1\n'
        '2026-05-10T14:30:55.000Z,54.123,-3.123,10.0,1\n'
    )
    driver_b_csv = (
        'Track name,Rowrah\n'
        'Date,2026-05-10\n'
        'Time,14:30:00\n'
        'Driver name,Driver B\n'
        'League,kartsim\n'
        'Class,cadet\n'
        'Session,Practice\n'
        '\n'
        'Time,Latitude,Longitude,Speed,Lap\n'
        '2026-05-10T14:30:00.000Z,54.123,-3.123,10.0,1\n'
        '2026-05-10T14:30:52.000Z,54.123,-3.123,10.0,1\n'
    )

    with (patch('auth.load_keys', return_value=mock_keys),
          patch('upload_handlers.DATA_DIR', temp_data_dir),
          patch('upload_handlers.db.get_track', return_value={}),
          patch('upload_handlers.db.load', return_value=pd.DataFrame()),
          patch('upload_handlers.populate_db.populate_single_session',
                return_value='2026_05_10_rowrah_14_30_practice')):

        # Upload Driver A
        resp_a = client.post(
            '/api/upload/stream',
            data=driver_a_csv,
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert resp_a.status_code == 200

        # Upload Driver B
        resp_b = client.post(
            '/api/upload/stream',
            data=driver_b_csv,
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'}
        )
        assert resp_b.status_code == 200

    # Both telemetry driver stems must exist in .active/ (and zero .csv files written)
    telemetry_dir = os.path.join(meeting_dir, 'telemetry')
    assert set(telemetry_store.list_driver_stems(telemetry_dir)) == {
        '14_30_practice_driver_a',
        '14_30_practice_driver_b',
    }
    assert [f for f in os.listdir(telemetry_dir) if f.endswith('.csv')] == []

    # Summary CSV must contain BOTH drivers!
    summary_path = os.path.join(meeting_dir, '14_30_practice.csv')
    assert os.path.exists(summary_path)

    df_summary = pd.read_csv(summary_path)
    assert len(df_summary) == 2
    drivers_in_summary = set(df_summary['Name'])
    assert drivers_in_summary == {'Driver A', 'Driver B'}
    assert set(df_summary['Pos']) == {1, 2}


def test_camera_projection_json_and_csv_parsing_and_files_upload(tmp_path: Any) -> None:
    """Verify camera_projection / legacy CSV header normalization and /api/upload/files persistence."""
    meta_json = upload_handlers.parse_json_metadata({
        'Track name': 'Buckmore Park',
        'Date': '2026-11-15',
        'Time': '12:30:00',
        'Driver name': 'Driver A',
        'League': 'rfactor2',
        'Class': 'Senior Rotax',
        'Session': 'Practice',
        'camera_projection': {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]},
    })
    assert meta_json.camera_projection == {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}

    meta_csv = upload_handlers.parse_csv_metadata_rows([
        ['Track name', 'Buckmore Park'],
        ['Date', '2026-11-15'],
        ['Time', '12:30:00'],
        ['Driver name', 'Driver A'],
        ['League', 'rfactor2'],
        ['Class', 'Senior Rotax'],
        ['Session', 'Practice'],
        ['camera_vfov_deg', '50'],
        ['camera_resolution_px', '1920x1080'],
    ])
    assert meta_csv.camera_projection == {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}

    # Also verify /api/upload/files persists and retains camera_projection across overwrites
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {
                'drivers': ['Driver A'],
                'leagues': ['*'],
            }
        }
    }

    class DummyCursor:
        def execute(self, query: str, params: Any = None) -> None:
            pass

        def fetchall(self) -> list[tuple[Any, ...]]:
            return []

        def fetchone(self) -> None:
            return None

        def __enter__(self) -> 'DummyCursor':
            return self

        def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
            pass

    class DummyConn:
        def cursor(self) -> DummyCursor:
            return DummyCursor()

        def commit(self) -> None:
            pass

        def rollback(self) -> None:
            pass

    results_csv = 'Pos,Positions Gained,No,Name,Laps,Time\n1,0,12,Driver A,5,5:00.000\n'
    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('upload_handlers.DATA_DIR', str(tmp_path)),
        patch.object(upload_handlers.db.__class__, 'conn', new_callable=PropertyMock, return_value=DummyConn()),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
        patch('upload_handlers.populate_db.populate_single_session', return_value='2026_11_15_rowrah_14_00_practice'),
        patch('upload_handlers.invalidate_plot_cache'),
    ):
        meta_payload = {
            'league': 'kartsim',
            'class_name': 'cadet',
            'track_name': 'Rowrah',
            'session_name': 'Practice',
            'session_start_datetime': '2026-11-15 14:00:00',
            'camera_projection': {'vfov_deg': 55.0, 'resolution_px': [2560, 1440]},
        }
        resp1 = client.post(
            '/api/upload/files',
            data={
                'metadata': (io.BytesIO(json.dumps(meta_payload).encode('utf-8')), 'metadata.json'),
                'results': (io.BytesIO(results_csv.encode('utf-8')), 'results.csv'),
            },
            content_type='multipart/form-data',
            headers={'X-API-Key': 'test_key'},
        )
        assert resp1.status_code == 200

        meta_path = tmp_path / 'kartsim' / 'cadet' / '2026_11_15_rowrah' / '14_00_practice_metadata.json'
        saved1 = json.loads(meta_path.read_text(encoding='utf-8'))
        assert saved1['camera_projection'] == {'vfov_deg': 55.0, 'resolution_px': [2560, 1440]}

        # Overwrite omitting camera_projection -> retains prior camera_projection
        meta_payload2 = {k: v for k, v in meta_payload.items() if k != 'camera_projection'}
        resp2 = client.post(
            '/api/upload/files',
            data={
                'metadata': (io.BytesIO(json.dumps(meta_payload2).encode('utf-8')), 'metadata.json'),
                'results': (io.BytesIO(results_csv.encode('utf-8')), 'results.csv'),
            },
            content_type='multipart/form-data',
            headers={'X-API-Key': 'test_key'},
        )
        assert resp2.status_code == 200
        saved2 = json.loads(meta_path.read_text(encoding='utf-8'))
        assert saved2['camera_projection'] == {'vfov_deg': 55.0, 'resolution_px': [2560, 1440]}


def test_process_telemetry_derivative_data_ned_quat_slip_angles() -> None:
    """Verify NED+FRD Ori Quat slip angles center around 0 deg rather than +-180 deg."""
    # Moving due North (lat increasing, lon constant -> course=0 deg) with heading=0 deg (identity quat)
    # and on the last point heading=355 deg (+5 deg course-heading wrap) with +5 deg toe.
    records = [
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
    meta = CSVSessionMetadata(
        track_name='Rowrah',
        session_start_datetime=datetime.datetime(2026, 11, 15, 14, 0),
        driver_name='Driver A',
        league='kartsim',
        class_name='cadet',
        session_name='Practice',
    )

    with patch('upload_handlers.db.get_track', return_value={}):
        df_telemetry, _, _ = upload_handlers.process_telemetry_derivative_data(records, meta, '/tmp')

    assert float(df_telemetry.iloc[1]['Slip Angle Rear']) == pytest.approx(0.0, abs=0.05)
    assert float(df_telemetry.iloc[1]['Slip Angle Front']) == pytest.approx(0.0, abs=0.05)
    assert float(df_telemetry.iloc[2]['Slip Angle Rear']) == pytest.approx(0.0, abs=0.05)
    # course=0, heading=355 -> rear slip = +5.0 deg; wheel heading = 355+5=360=0 -> front slip = 0.0 deg
    assert float(df_telemetry.iloc[3]['Slip Angle Rear']) == pytest.approx(5.0, abs=0.05)
    assert float(df_telemetry.iloc[3]['Slip Angle Front']) == pytest.approx(0.0, abs=0.05)


def test_process_telemetry_summary_from_columns_matches_derivative_data() -> None:
    """Verify columnar summary computation matches process_telemetry_derivative_data identically."""
    start_dt = datetime.datetime(2026, 11, 20, 18, 30, 36)
    midnight = datetime.datetime(2026, 11, 20)
    track_data = db.get_track('PFI')
    assert track_data is not None and track_data.get('center_line')
    cl = track_data['center_line']
    origin = rfactor.get_track_origin('PFI')

    # Invert approximate rFactor local (x, z) around PFI centerline so we exercise x/z->GPS + lap detection
    # by constructing two full laps along the centerline coordinates plus an out-of-bounds outlier point.
    # For GPS-based test, use centerline lat/lon directly; for x/z test, place near PFI origin with 1 lap.
    n_pts = len(cl)
    records_xz: list[dict[str, Any]] = []
    time_vals: list[float] = []
    x_vals: list[float] = []
    z_vals: list[float] = []
    wet_vals: list[float] = []

    for lap_idx in range(2):
        for idx, pt in enumerate(cl[::10]):
            t = start_dt + datetime.timedelta(seconds=lap_idx * 68.0 + idx * 0.2)
            # Small realistic local coords in meters around origin (exercise x/z conversion)
            xv = (idx * 3.0) % 120.0
            zv = (idx * 2.5) % 100.0
            if lap_idx == 0 and idx == 0:
                xv, zv = 1e7, 1e7  # Geographic outlier to filter out
            records_xz.append({
                'Time': t.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z',
                'x': xv,
                'z': zv,
                'Speed': 20.0,
                'Avg Track Wetness': 0.04,  # Damp
            })
            time_vals.append((t - midnight).total_seconds())
            x_vals.append(xv)
            z_vals.append(zv)
            wet_vals.append(0.04)

    session_xz = CSVSessionMetadata(
        driver_name='Driver A',
        track_name='PFI',
        league='kartsim',
        class_name='iame_waterswift_restricted_cadet_uk',
        session_name='Practice',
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

    # Case B: GPS-only session with centerline lap crossings across 2 full laps + outlier + Wet condition
    records_gps: list[dict[str, Any]] = []
    gps_t: list[float] = []
    gps_lat: list[float] = []
    gps_lon: list[float] = []
    gps_wet: list[float] = []
    step_cl = cl[::5]
    for lap_idx in range(2):
        for idx, pt in enumerate(step_cl):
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
    # Close loop back onto S/F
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

    session_gps = CSVSessionMetadata(
        driver_name='Driver B',
        track_name='PFI',
        league='club100',
        class_name='cadet',
        session_name='Heat 1',
        session_start_datetime=start_dt,
        has_seconds=True,
        origin=origin,
    )
    assert n_pts > 0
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

    # Case C: unknown acevo track raises NotFound
    session_unknown = CSVSessionMetadata(
        driver_name='Driver A',
        track_name='Unknown Circuit',
        league='acevo',
        class_name='gt3',
        session_name='Practice',
        session_start_datetime=start_dt,
    )
    with patch('upload_handlers.db.get_track', return_value={}):
        with pytest.raises(NotFound):
            upload_handlers.process_telemetry_summary_from_columns(
                {'Time': np.array([1.0]), 'x': np.array([0.0]), 'z': np.array([0.0])},
                session_unknown,
            )


def test_stream_upload_mid_stream_live_flush_and_readable_brtc(tmp_path: Path) -> None:
    """Verify active BRT1 streaming flushes mid-stream and stays readable via ensure_readable_brtc."""
    client = app.app.test_client()
    mock_keys = {
        'test_key': {
            'upload_sessions': {'drivers': ['Driver A'], 'leagues': ['kartsim']},
            'see_telemetry': True,
        }
    }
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

    full_bytes = encode_brt1_stream(meta, channels, records_part1 + records_part2) + encode_brt1_chunk(0xFF, b'')
    # Split inside the stream after 300 samples so >256 chunks are processed before the next read()
    header_plus_300 = encode_brt1_stream(meta, channels, records_part1)
    split_pos = len(header_plus_300)
    part1 = full_bytes[:split_pos]
    part2 = full_bytes[split_pos:]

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
        patch('auth.load_keys', return_value=mock_keys),
        patch('upload_handlers.DATA_DIR', str(tmp_path)),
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
                p_man = telemetry_brtc.read_brtc_manifest(pair[0])
                observed_mid_stream['mid_rows'] = p_man.get('row_count')

        resp = client.post(
            '/api/upload/stream',
            headers={'X-API-Key': 'test_key', 'Content-Type': 'application/octet-stream'},
            input_stream=_TwoStageStream(part1, part2, _inspect_mid_stream),
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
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
    mock_keys = {
        'test_key': {
            'upload_sessions': {'drivers': ['Driver A'], 'leagues': ['kartsim']},
            'see_telemetry': True,
        }
    }
    meeting_dir = tmp_path / 'kartsim' / 'cadet' / '2026_05_10_rowrah'
    tel_dir = meeting_dir / 'telemetry'
    tel_dir.mkdir(parents=True)
    stem = '14_30_practice_driver_a'

    # 68 channels mimicking KartSim rFactor plugin
    ch_names = ['Time', 'x', 'z', 'Speed', 'Avg Track Wetness'] + [f'AuxCh{i}' for i in range(63)]
    ch_scales = [0.001, 0.01, 0.01, 0.01, 0.001] + [0.01] * 63
    m = len(ch_names)

    # Preexisting primary.brtc with 1,000 rows (t = 52200.00..52209.99 -> 14:30:00..14:30:09.99)
    n_pre = 1000
    pre_cols = {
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

    # Build 20,000-sample 68-channel BRT1 stream starting at t = 5.00s (14:30:05.00 -> prunes 500 preexisting rows)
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
    raw_stream.extend(encode_brt1_chunk(0x01, b'BRT1'))
    raw_stream.extend(encode_brt1_chunk(
        0x02, json.dumps({'metadata': meta, 'channels': channels_spec}).encode('utf-8')
    ))
    base_row = [5.0, 25.0, 12.5, 20.0, 0.0] + [float(i) for i in range(63)]
    raw_stream.extend(encode_brt1_chunk(0x03, struct.pack(f'<{m}d', *base_row)))

    delta_row = [10, 1, 1, 0, 0] + [0] * 63
    delta_bytes = struct.pack(f'<{m}h', *delta_row)
    single_chunk = encode_brt1_chunk(0x04, delta_bytes)
    raw_stream.extend(single_chunk * (n_new - 1))
    raw_stream.extend(encode_brt1_chunk(0xFF, b''))
    compressed_stream = brotli.compress(bytes(raw_stream), quality=4)

    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('upload_handlers.DATA_DIR', str(tmp_path)),
        patch('upload_handlers.db.get_track', return_value={}),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
        patch(
            'upload_handlers.populate_db.populate_single_session',
            return_value='2026_05_10_rowrah_14_30_practice',
        ),
    ):
        resp = client.post(
            '/api/upload/stream',
            data=compressed_stream,
            headers={
                'X-API-Key': 'test_key',
                'Content-Type': 'application/octet-stream',
                'Content-Encoding': 'br',
            },
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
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

    # Part 2: Aborted stream after valid chunks keeps partial segment via _segment_has_any_samples
    abort_stem = '15_00_practice_driver_a'
    abort_meta = dict(meta, Time='15:00:00')
    partial_raw = bytearray()
    partial_raw.extend(encode_brt1_chunk(0x01, b'BRT1'))
    partial_raw.extend(encode_brt1_chunk(
        0x02, json.dumps({'metadata': abort_meta, 'channels': channels_spec}).encode('utf-8')
    ))
    partial_raw.extend(encode_brt1_chunk(0x03, struct.pack(f'<{m}d', *base_row)))
    partial_raw.extend(single_chunk * 5)
    partial_raw.extend(b'\x20\x00\x04\x01\x02')  # Truncated trailing chunk

    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('upload_handlers.DATA_DIR', str(tmp_path)),
        patch('upload_handlers.db.get_track', return_value={}),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
        patch(
            'upload_handlers.populate_db.populate_single_session',
            return_value='2026_05_10_rowrah_15_00_practice',
        ),
    ):
        resp_abort = client.post(
            '/api/upload/stream',
            data=bytes(partial_raw),
            headers={'X-API-Key': 'test_key', 'Content-Type': 'application/octet-stream'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        )
        assert resp_abort.status_code == 400

    abort_prim = tel_dir / f'{abort_stem}.active' / '_primary'
    segs_kept = list(abort_prim.glob('*.brt1'))
    assert len(segs_kept) == 1
    assert upload_handlers._segment_has_any_samples(str(segs_kept[0])) is True

    # Part 3: Aborted stream with 0 valid samples cleans up segment and empty .active dir
    empty_stem = '16_00_practice_driver_a'
    empty_meta = dict(meta, Time='16:00:00')
    empty_abort = bytearray()
    empty_abort.extend(encode_brt1_chunk(0x01, b'BRT1'))
    empty_abort.extend(encode_brt1_chunk(
        0x02, json.dumps({'metadata': empty_meta, 'channels': channels_spec}).encode('utf-8')
    ))
    empty_abort.extend(b'\x02\x00\x77\x00\x00')  # Unknown chunk type before any sample

    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('upload_handlers.DATA_DIR', str(tmp_path)),
        patch('upload_handlers.db.get_track', return_value={}),
        patch('upload_handlers.db.load', return_value=pd.DataFrame()),
    ):
        resp_empty = client.post(
            '/api/upload/stream',
            data=bytes(empty_abort),
            headers={'X-API-Key': 'test_key', 'Content-Type': 'application/octet-stream'},
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        )
        assert resp_empty.status_code == 400

    assert not (tel_dir / f'{empty_stem}.active').exists()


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

    # Construct 2 full laps with deliberate 1.5 m racing-line offset toward the crossing branch at (0, 0):
    # - Along Eastward leg y=0 (x in [-40, 40]), offset y = -1.5 m (at x=0, wrong Northward leg has dist 0 m!)
    # - Along Northward leg x=0 (y in [-40, 40]), offset x = +1.5 m (at y=0, wrong Eastward leg has dist 0 m!)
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

    # Compatibility wrappers must return identical results
    assert np.array_equal(
        laps, _telemetry_native.detect_lap_crossings(drv_lat, drv_lon, cl_lat, cl_lon, cl_dist, lap_len)
    )
    assert np.allclose(
        dists,
        _telemetry_native.interpolate_lap_distances(drv_lat, drv_lon, laps, cl_lat, cl_lon, cl_dist, lap_len),
    )

    # 2. Starting directly ON the bridge (i=0 at x=0, y=-1.5 moving East -> ~60 m, not ~980 m)
    start_on_bridge_xy = [
        (float(x), -1.5) for x in np.arange(0.0, 120.0, 2.0)
    ]
    sob_lat = np.array([lat0 + py / m_lat for _, py in start_on_bridge_xy], dtype=np.float64)
    sob_lon = np.array([lon0 + px / m_lon for px, _ in start_on_bridge_xy], dtype=np.float64)
    sob_laps, sob_dists = _telemetry_native.match_track_laps_and_distances(
        sob_lat, sob_lon, cl_lat, cl_lon, cl_dist, lap_len
    )
    assert np.all(sob_laps == 1)
    assert 55.0 <= sob_dists[0] <= 65.0
    assert np.all(np.diff(sob_dists) > 0.0)

    # 3. Driving backwards across the bridge (Westward along y=-1.5)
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
    bridge_idx = 24  # ~60 m mark right over the bridge
    gap_lat[bridge_idx] = np.nan
    gap_lon[bridge_idx] = np.nan
    # Genuine teleport from x~150 to Northward leg (x=0, y=-50) for the last 20 samples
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
        (0.0, 0.0),
        (100.0, 0.0),
        (100.0, 80.0),
        (0.0, 80.0),
        (0.0, 1.2),
        (100.0, 1.2),
        (100.0, -80.0),
        (0.0, -80.0),
    ]
    pcl, plap_len = _meters_loop_to_centerline(par_wp, step_m=2.0, lat0=lat0, lon0=lon0)
    pcl_lat = np.array([p['lat'] for p in pcl], dtype=np.float64)
    pcl_lon = np.array([p['lon'] for p in pcl], dtype=np.float64)
    pcl_dist = np.array([p['dist'] for p in pcl], dtype=np.float64)
    # Drive along first straight (y=0) shifted +0.8 m toward the parallel return straight (y=1.2, only 0.4 m away!)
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

    # Open-loop square track where cl[-1] stops 4 m before cl[0]
    sq_wp = [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)]
    cl, lap_len = _meters_loop_to_centerline(sq_wp, step_m=2.0, close_gap_m=4.0, lat0=lat0, lon0=lon0)
    assert cl[-1]['dist'] < lap_len - 2.0
    cl_lat = np.array([p['lat'] for p in cl], dtype=np.float64)
    cl_lon = np.array([p['lon'] for p in cl], dtype=np.float64)
    cl_dist = np.array([p['dist'] for p in cl], dtype=np.float64)

    # S/F wobble right around (0, 0): L-0.2 -> +0.2 -> L-0.2 -> +0.3, then continue lap,
    # then take a mid-lap shortcut (>0.5*L forward jump from ~60m to ~320m), then cross S/F to lap 2.
    pts_xy = [
        (0.0, 0.2),   # L - 0.2
        (0.2, 0.0),   # +0.2
        (0.0, 0.2),   # L - 0.2 (backwards wobble across S/F)
        (0.3, 0.0),   # +0.3
    ]
    pts_xy.extend([(float(x), 0.0) for x in np.arange(4.0, 62.0, 4.0)])     # 4m .. 60m
    pts_xy.extend([(0.0, float(y)) for y in np.arange(80.0, 0.0, -4.0)])   # 320m .. 396m (shortcut from 60m -> 320m)
    pts_xy.extend([(float(x), 0.0) for x in np.arange(0.0, 44.0, 4.0)])    # cross S/F into Lap 2 (0m .. 40m)

    d_lat = np.array([lat0 + py / m_lat for _, py in pts_xy], dtype=np.float64)
    d_lon = np.array([lon0 + px / m_lon for px, _ in pts_xy], dtype=np.float64)
    laps, dists = _telemetry_native.match_track_laps_and_distances(
        d_lat, d_lon, cl_lat, cl_lon, cl_dist, lap_len
    )
    # Wobble at S/F must stay Lap 2 without creating a spurious Lap 3; shortcut must not swallow the real S/F crossing
    assert list(np.unique(laps)) == [1, 2, 3]
    assert laps[0] == 1
    assert np.all(laps[1:39] == 2)
    assert np.all(laps[39:] == 3)
    assert dists[38] == pytest.approx(396.0, abs=0.5)
    assert dists[39] == pytest.approx(0.0, abs=0.1)
    assert dists[-1] == pytest.approx(40.0, abs=0.5)

    # Real PFI centerline test: 2 full laps with 1.5 m lateral offset through Litchfield Bridge (~152 m & ~353 m)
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
    # Apply ~1.5 m lateral offset around the bridge crossings so static nearest-vertex fails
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
