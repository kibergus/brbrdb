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

"""Tests for the telemetry upload page and /api/upload/stream endpoint."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

import app
import telemetry_store
import upload_handlers

REMOTE_ENV = {'REMOTE_ADDR': '192.168.1.100'}
UPLOAD_URL = '/session/club100_south/cadet_slw/2026-09-13/Lydd/practice_1/upload_telemetry'
MOCK_KEYS = {
    'no_tel_key': {'see_telemetry': False, 'see_leagues': ['*']},
    'has_tel_key': {
        'see_telemetry': {'leagues': ['club100_south'], 'drivers': ['*']},
        'upload_sessions': {'leagues': ['club100_south'], 'drivers': ['Test Driver']},
        'see_leagues': ['*'],
    },
}


@pytest.fixture(autouse=True)
def mock_upload_handlers_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upload_handlers, 'DATA_DIR', str(tmp_path))


def _make_mock_session() -> MagicMock:
    sess = MagicMock()
    sess.meeting_dir = '/dummy'
    sess.session_id = 'practice_1'
    sess.session_name = 'Practice 1'
    sess.session_start_datetime = '2026-09-13 10:31:00'
    sess.meeting_folder = '2026_09_13_Lydd'
    sess.track_name = 'Lydd'
    return sess


def _make_stream_csv(session_id: str = 'practice_1', extra_channels: bool = False) -> str:
    header = (
        'Format,RaceTools CSV\n'
        'Track name,Lydd\n'
        'Date,2026-09-13\n'
        'Time,10:31:00\n'
        'Driver name,Test Driver\n'
        'League,club100_south\n'
        'Class,cadet_slw\n'
        'Session,Practice 1\n'
        f'Session ID,{session_id}\n'
        'Distance to rear axle,1.5\n\n'
    )
    if extra_channels:
        return header + (
            'Record,Time,Latitude,Longitude,Altitude,Speed,GForceLat,GForceLon,'
            'GForceVert,Yaw Rate,Pitch Rate,Roll Rate,Lap,Lap Distance\n'
            '1,10:31:00.000,51.0500000,-0.1500000,45.00,15.200,0.150,-0.250,0.980,-15.000,10.000,5.000,1,0.00\n'
            '2,10:31:00.040,51.0500100,-0.1500010,45.02,15.250,0.155,-0.245,0.982,-14.800,9.900,5.050,1,0.61\n'
        )
    return header + (
        'Record,Time,Latitude,Longitude,Speed\n'
        '1,10:31:00.000,51.05,-0.15,15.2\n'
    )


def test_detect_distance_to_rear_axle() -> None:
    assert upload_handlers.detect_distance_to_rear_axle('club100_south/cadet_slw') == 1.5
    assert upload_handlers.detect_distance_to_rear_axle('fat_karting/cadet_uk') == 0.45
    assert upload_handlers.detect_distance_to_rear_axle('rotax/senior') is None
    assert upload_handlers.detect_distance_to_rear_axle(None) is None


def test_upload_telemetry_page_acl_get() -> None:
    client = app.app.test_client()
    mock_session = _make_mock_session()

    with (
        patch('auth.load_keys', return_value=MOCK_KEYS),
        patch('app.db.find_sessions', return_value=[mock_session]) as mock_find,
        patch('app.db.has_telemetry', return_value=True) as mock_has_tel,
        patch('app.db.get_session_drivers', return_value=['Test Driver']),
        patch('app.plot_handlers.get_hero_names', return_value=['Test Driver']),
    ):
        client.set_cookie('auth_key', 'no_tel_key')
        assert client.get(UPLOAD_URL, environ_base=REMOTE_ENV).status_code == 403

        client.set_cookie('auth_key', 'has_tel_key')
        resp_ok = client.get(UPLOAD_URL, environ_base=REMOTE_ENV)
        assert resp_ok.status_code == 200
        html = resp_ok.get_data(as_text=True)
        for token in (
            'Upload Telemetry', 'Test Driver', '1.5', '/api/upload/stream',
            'RaceBox Micro Direct Download', 'raceboxConnectBtn',
            'Web Bluetooth', 'tabBtnRacebox', 'tabBtnFile',
        ):
            assert token in html

        mock_has_tel.return_value = False
        resp_no_tel = client.get(UPLOAD_URL, environ_base=REMOTE_ENV)
        assert resp_no_tel.status_code == 200
        html_no_tel = resp_no_tel.get_data(as_text=True)
        assert 'No Telemetry Yet' not in html_no_tel
        assert 'Telemetry Available' not in html_no_tel

        mock_find.return_value = []
        assert client.get(UPLOAD_URL, environ_base=REMOTE_ENV).status_code == 404


def test_session_view_shows_upload_button() -> None:
    client = app.app.test_client()
    mock_df = pd.DataFrame([{
        'SessionID': 'practice_1', 'Name': 'Test Driver', 'Lap': 1,
        'LapTime': '1:00.000', 'LapTimeSeconds': 60.0, 'LapTimeDeleted': False,
        'Pos': 1, 'PositionsGained': 0, 'SessionName': 'Practice 1',
        'DateTime': '2026-09-13 10:31:00', 'TrackName': 'Lydd',
    }])
    mock_session = _make_mock_session()

    with (
        patch('auth.load_keys', return_value=MOCK_KEYS),
        patch('app.db.find_sessions', return_value=[mock_session]),
        patch('app.db.has_telemetry', return_value=True) as mock_has_tel,
        patch('app.db.load', return_value=mock_df),
        patch('app.db.load_penalties', return_value=pd.DataFrame()),
        patch('app.db.get_overlapping_videos', return_value=[]),
        patch('app.plot_handlers.get_hero_names', return_value=['Test Driver']),
    ):
        client.set_cookie('auth_key', 'has_tel_key')
        for has_tel in (True, False):
            mock_has_tel.return_value = has_tel
            resp = client.get('/session/club100_south/cadet_slw/2026-09-13/Lydd/practice_1', environ_base=REMOTE_ENV)
            assert resp.status_code == 200
            html = resp.get_data(as_text=True)
            assert 'Telemetry' in html
            assert 'upload-telemetry-btn' in html
            assert UPLOAD_URL in html
            assert ('upload-telemetry-btn-pill' in html) is (not has_tel)


def test_upload_telemetry_post_stream_endpoint(tmp_path: Path) -> None:
    client = app.app.test_client()

    with patch('auth.load_keys', return_value=MOCK_KEYS):
        client.set_cookie('auth_key', 'no_tel_key')
        resp_denied = client.post(
            '/api/upload/stream',
            data=_make_stream_csv(),
            content_type='text/csv; charset=utf-8',
            environ_base=REMOTE_ENV,
        )
        assert resp_denied.status_code == 403

    for subdir, extra_channels in (('basic', False), ('racebox', True)):
        data_root = tmp_path / subdir
        data_root.mkdir()
        with (
            patch('auth.load_keys', return_value=MOCK_KEYS),
            patch('upload_handlers.DATA_DIR', str(data_root)),
            patch(
                'upload_handlers.populate_db.populate_single_session',
                return_value='2026_09_13_Lydd_practice_1',
            ),
            patch('upload_handlers.invalidate_plot_cache'),
        ):
            client.set_cookie('auth_key', 'has_tel_key')
            resp = client.post(
                '/api/upload/stream',
                data=_make_stream_csv(extra_channels=extra_channels),
                content_type='text/csv; charset=utf-8',
                environ_base=REMOTE_ENV,
            )
            assert resp.status_code == 200
            assert 'imported successfully' in resp.get_json()['message']

        if extra_channels:
            seg_files = list(data_root.rglob('*.brt1'))
            assert len(seg_files) == 1
            _, channels, _, cols, _ = telemetry_store.read_brt1_segment(str(seg_files[0]))
            for ch in ('GForceLat', 'GForceLon', 'GForceVert', 'Yaw Rate', 'Pitch Rate', 'Roll Rate'):
                assert ch in channels
            assert cols['Yaw Rate'][0] == pytest.approx(-15.0, abs=1e-2)


def test_stream_upload_rejects_malicious_session_id() -> None:
    client = app.app.test_client()
    with patch('auth.load_keys', return_value=MOCK_KEYS):
        client.set_cookie('auth_key', 'has_tel_key')
        for mal_id in ('../../evil', '/tmp/evil', 'evil/test', '..\\evil'):
            resp = client.post(
                '/api/upload/stream',
                data=_make_stream_csv(session_id=mal_id),
                content_type='text/csv; charset=utf-8',
                environ_base=REMOTE_ENV,
            )
            assert resp.status_code == 400
            err = resp.get_json()['error']
            assert 'Invalid Session ID' in err or 'Invalid path' in err
