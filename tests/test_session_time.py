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

"""Tests for session_time parsing, timezone conversion, and overwrite rules."""

import datetime
import io
import json
import logging
import os
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import app
import session_time


def test_parse_session_start_datetime_formats_and_timezones() -> None:
    cases: list[tuple[str | datetime.datetime, str | None, datetime.datetime, bool]] = [
        # Naive formats
        ('2026-05-10 14:30', None, datetime.datetime(2026, 5, 10, 14, 30), False),
        ('2026-05-10 14:30:25', None, datetime.datetime(2026, 5, 10, 14, 30, 25), True),
        ('2026-05-10 14:30:25.148', None, datetime.datetime(2026, 5, 10, 14, 30, 25), True),
        # Aware ISO 8601 -> track-local BST/GMT + DST transitions
        ('2026-05-10T13:30:25.148+00:00', 'Buckmore Park', datetime.datetime(2026, 5, 10, 14, 30, 25), True),
        ('2026-05-10T13:30:25Z', 'Buckmore Park', datetime.datetime(2026, 5, 10, 14, 30, 25), True),
        ('2026-05-10T14:30:25+01:00', 'Buckmore Park', datetime.datetime(2026, 5, 10, 14, 30, 25), True),
        ('2026-05-10T13:30+00:00', 'Buckmore Park', datetime.datetime(2026, 5, 10, 14, 30), False),
        ('2026-07-15T10:00:00Z', 'Buckmore Park', datetime.datetime(2026, 7, 15, 11, 0, 0), True),
        ('2026-01-15T10:00:00Z', 'Buckmore Park', datetime.datetime(2026, 1, 15, 10, 0, 0), True),
        ('2026-03-29T00:30:00Z', 'Buckmore Park', datetime.datetime(2026, 3, 29, 0, 30, 0), True),
        ('2026-03-29T02:30:00Z', 'Buckmore Park', datetime.datetime(2026, 3, 29, 3, 30, 0), True),
        ('2026-10-25T00:30:00Z', 'Buckmore Park', datetime.datetime(2026, 10, 25, 1, 30, 0), True),
        ('2026-10-25T03:30:00Z', 'Buckmore Park', datetime.datetime(2026, 10, 25, 3, 30, 0), True),
        # US & Germany tracks
        ('2026-10-10T17:34:25Z', 'Gulf Coast Karters', datetime.datetime(2026, 10, 10, 12, 34, 25), True),
        ('2026-10-10T19:34:25Z', 'Willow Springs reverse', datetime.datetime(2026, 10, 10, 12, 34, 25), True),
        ('2026-10-10T10:34:25Z', 'Kartbahn Walldorf', datetime.datetime(2026, 10, 10, 12, 34, 25), True),
        # datetime.datetime inputs (naive and aware)
        (datetime.datetime(2026, 5, 10, 14, 30, 0, 500000), None, datetime.datetime(2026, 5, 10, 14, 30, 0), True),
        (
            datetime.datetime(2026, 7, 15, 10, 0, tzinfo=datetime.timezone.utc),
            'Buckmore Park',
            datetime.datetime(2026, 7, 15, 11, 0, 0),
            False,
        ),
    ]
    for raw_val, track, expected_dt, expected_has_s in cases:
        dt, has_s = session_time.parse_session_start_datetime(raw_val, track_name=track)
        assert dt == expected_dt
        assert has_s is expected_has_s


def test_track_timezone_and_tolerant_parser(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        dt, _ = session_time.parse_session_start_datetime(
            '2026-07-15T10:00:00Z', track_name='Totally Unknown Fantasy Kartway'
        )
    assert dt == datetime.datetime(2026, 7, 15, 11, 0, 0)
    assert 'falling back to Europe/London' in caplog.text

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        tz_none = session_time.get_track_timezone(None)
    assert tz_none.key == 'Europe/London'
    assert 'No track name provided' in caplog.text

    fake_db = MagicMock()
    fake_db.get_track.return_value = {'timezone': 'Asia/Tokyo'}
    assert session_time.get_track_timezone('Custom Circuit', db=fake_db).key == 'Asia/Tokyo'

    assert session_time.parse_session_start_datetime_tolerant('2026-05-10 14:30') == datetime.datetime(2026, 5, 10, 14, 30)  # noqa: E501
    assert session_time.parse_session_start_datetime_tolerant('2026-05-10T14:30:25Z') == datetime.datetime(2026, 5, 10, 14, 30, 25)  # noqa: E501
    assert session_time.parse_session_start_datetime_tolerant(
        datetime.datetime(2026, 5, 10, 14, 30, tzinfo=datetime.timezone.utc)
    ) == datetime.datetime(2026, 5, 10, 14, 30)
    with pytest.raises(ValueError, match='Invalid session_start_datetime format'):
        session_time.parse_session_start_datetime_tolerant('not-a-date')


def test_invalid_input_error() -> None:
    bad_inputs: tuple[Any, ...] = (
        'garbage', '2026/05/10 14:30', '2026-05-10', '14:30:00', '',
        '2026-05-10T14:30', '2026-02-30 14:30', '2026-13-01 10:00:00', 12345,
    )
    for bad_input in bad_inputs:
        with pytest.raises(ValueError, match='Invalid session_start_datetime format'):
            session_time.parse_session_start_datetime(bad_input)


def test_overwrite_rule() -> None:
    stored = datetime.datetime(2026, 10, 10, 12, 34, 25)
    cases: list[tuple[datetime.datetime | None, datetime.datetime, bool, datetime.datetime]] = [
        (stored, datetime.datetime(2026, 10, 10, 12, 34, 0), False, stored),
        (stored, datetime.datetime(2026, 10, 10, 12, 35, 0), False, stored),
        (stored, datetime.datetime(2026, 10, 10, 12, 32, 0), False, stored),
        (stored, datetime.datetime(2026, 10, 10, 12, 45, 0), False, datetime.datetime(2026, 10, 10, 12, 45, 0)),
        (stored, datetime.datetime(2026, 10, 10, 12, 34, 50), True, datetime.datetime(2026, 10, 10, 12, 34, 50)),
        (stored, datetime.datetime(2026, 10, 10, 12, 34, 0), True, datetime.datetime(2026, 10, 10, 12, 34, 0)),
        (None, datetime.datetime(2026, 10, 10, 12, 34, 0), False, datetime.datetime(2026, 10, 10, 12, 34, 0)),
    ]
    for existing, incoming, has_sec, expected in cases:
        assert session_time.resolve_start_datetime_overwrite(existing, incoming, has_sec) == expected


def test_files_upload_endpoint_formats_and_preservation(tmp_path: Path) -> None:
    client = app.app.test_client()
    mock_keys = {'test_key': {'upload_sessions': {'drivers': ['Driver A'], 'leagues': ['*']}}}
    data_dir = str(tmp_path)

    def post_upload(meta: dict[str, Any]) -> Any:
        return client.post(
            '/api/upload/files',
            data={
                'metadata': (io.BytesIO(json.dumps(meta).encode('utf-8')), 'metadata.json'),
                'results': (io.BytesIO(b'Pos,Name\n1,Driver A\n'), 'results.csv'),
            },
            content_type='multipart/form-data',
            headers={'X-API-Key': 'test_key'},
            environ_base={'REMOTE_ADDR': '127.0.0.1'},
        )

    base_meta = {
        'league': 'kartsim',
        'class_name': 'cadet',
        'track_name': 'Buckmore Park',
        'session_name': 'Race 1',
    }
    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('upload_handlers.DATA_DIR', data_dir),
        patch('upload_handlers.populate_db.populate_single_session', return_value='test_session_id'),
    ):
        res_bad = post_upload({**base_meta, 'track_name': 'Rowrah', 'session_start_datetime': 'bad-format'})
        assert res_bad.status_code == 400
        assert 'Invalid session_start_datetime format' in res_bad.get_json()['error']

        expected_dir = os.path.join(data_dir, 'kartsim', 'cadet', '2026_10_10_buckmore_park')
        first_meta_file = os.path.join(expected_dir, '12_34_race_1_metadata.json')
        second_meta_file = os.path.join(expected_dir, '12_45_race_1_metadata.json')

        # 1. Partial live timing (UTC+00:00 with ms -> 12:34:25 BST local)
        assert post_upload({**base_meta, 'session_start_datetime': '2026-10-10T11:34:25.148+00:00'}).status_code == 200
        assert json.loads(Path(first_meta_file).read_text('utf-8'))['session_start_datetime'] == '2026-10-10 12:34:25'

        # 2. Minute-only follow-up preserves high-resolution seconds
        assert post_upload({**base_meta, 'session_start_datetime': '2026-10-10 12:34'}).status_code == 200
        assert json.loads(Path(first_meta_file).read_text('utf-8'))['session_start_datetime'] == '2026-10-10 12:34:25'

        # 3. Genuine >=5min change creates updated session start time
        assert post_upload({**base_meta, 'session_start_datetime': '2026-10-10 12:45'}).status_code == 200
        assert json.loads(Path(second_meta_file).read_text('utf-8'))['session_start_datetime'] == '2026-10-10 12:45'

        # 4. New seconds-bearing upload overwrites previous value
        assert post_upload({**base_meta, 'session_start_datetime': '2026-10-10 12:45:50'}).status_code == 200
        assert json.loads(Path(second_meta_file).read_text('utf-8'))['session_start_datetime'] == '2026-10-10 12:45:50'
