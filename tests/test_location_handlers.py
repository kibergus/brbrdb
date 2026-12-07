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

import struct
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import brotli  # type: ignore[import-untyped]
import numpy as np
import pandas as pd

import app as flask_app
import location_handlers


def _decode_channel_payload(data: bytes) -> tuple[float, float, list[float]]:
    decompressed = brotli.decompress(data)
    reconstructed: list[float] = []
    first_offset = 0.0
    first_scale = 1.0
    pos = 0
    block_idx = 0
    while pos + 20 <= len(decompressed):
        offset_val, scale, count = struct.unpack('<ddI', decompressed[pos:pos + 20])
        if block_idx == 0:
            first_offset = offset_val
            first_scale = scale
        pos += 20
        deltas = np.frombuffer(decompressed[pos:pos + count * 2], dtype=np.int16)
        pos += count * 2
        curr = 0.0
        for d in deltas:
            if d == -32768:
                reconstructed.append(np.nan)
            else:
                curr += int(d)
                reconstructed.append(offset_val + curr * scale)
        block_idx += 1
    return first_offset, first_scale, reconstructed


def _make_session(
    session_id: str,
    *,
    meeting_dir: str = '/tmp/fake_meeting',
    session_name: str | None = None,
    session_start_datetime: str | None = None,
    track_conditions: str | None = None,
    league: str | None = None,
    class_name: Any = None,
    date: str | None = None,
    track_name: str | None = None,
) -> MagicMock:
    s = MagicMock()
    s.session_id = session_id
    s.meeting_dir = meeting_dir
    s.session_name = session_name or session_id
    s.session_start_datetime = session_start_datetime or '2026-08-29 14:59'
    s.track_conditions = track_conditions
    s.league = league
    s.class_name = class_name
    s.date = date
    s.track_name = track_name
    s.camera_projection = None
    return s


def _make_telemetry_dir(tmp_path: Path, name: str = 'meeting') -> tuple[Path, Path]:
    meeting_dir = tmp_path / name
    telemetry_dir = meeting_dir / 'telemetry'
    telemetry_dir.mkdir(parents=True, exist_ok=True)
    return meeting_dir, telemetry_dir


def _write_telemetry_csv(
    telemetry_dir: Path,
    filename: str,
    *,
    driver: str = 'Alice',
    header_key: str = 'Driver name',
    columns: str = 'Record,Time,Latitude,Longitude,Lap',
    rows: list[str] | None = None,
) -> Path:
    body_rows = rows if rows is not None else ['1,2026-08-29T14:59:00Z,50.0,-1.0,1']
    content = '\n'.join([
        'Format,RaceTools CSV',
        f'{header_key},{driver}',
        '',
        columns,
        *body_rows,
    ]) + '\n'
    path = telemetry_dir / filename
    path.write_text(content, encoding='utf-8')
    return path


def _location_client() -> Any:
    return flask_app.app.test_client()


# ---------------------------------------------------------------------------
# 1. Pure Helper & Parsing Unit Tests
# ---------------------------------------------------------------------------


def test_display_name_match_session_and_scalar_helpers() -> None:
    assert location_handlers._get_display_name('14_59_practice_alice_driver.csv') == '14:59 Practice'
    assert location_handlers._get_display_name('10_00_qualifying.csv') == '10:00 Qualifying'
    assert location_handlers._get_display_name('simple.csv') == 'simple.csv'
    assert location_handlers._get_display_name('12_30_final_race.csv') == '12:30 Final'

    sessions = [_make_session('p1'), _make_session('p1_long'), _make_session('qualifying')]
    assert location_handlers._match_session('p1_driver.csv', sessions) == 'p1'
    assert location_handlers._match_session('p1_long_driver.csv', sessions) == 'p1_long'
    assert location_handlers._match_session('qualifying.csv', sessions) == 'qualifying'
    assert location_handlers._match_session('unknown.csv', sessions) is None
    assert location_handlers._match_session('p1_2_driver.csv', sessions) == 'p1'

    assert location_handlers._parse_lap_time(0.0) == 'Unknown'
    assert location_handlers._parse_lap_time(-1.0) == 'Unknown'
    assert location_handlers._parse_lap_time(54.123) == '54.123'
    assert location_handlers._parse_lap_time(65.2) == '1:05.200'

    assert location_handlers.get_time_at_distance([], 10.0) is None
    assert location_handlers.get_time_at_distance(
        [{'dist': 0.0, 'time': 0.0}, {'dist': 100.0, 'time': 10.0}], 25.0
    ) == 2.5

    outlier_laps: list[dict[str, Any]] = [
        {'lap_num': 0, 'duration': 5000.0, 'is_outlap': True, 'is_valid': False},
        {'lap_num': 1, 'duration': 50.0, 'is_valid': True},
        {'lap_num': 2, 'duration': 52.0, 'is_valid': True},
        {'lap_num': 3, 'duration': 600.0, 'is_valid': True},
    ]
    location_handlers._filter_long_outlier_laps(outlier_laps)
    assert outlier_laps[1]['is_valid'] is True
    assert outlier_laps[2]['is_valid'] is True
    assert outlier_laps[3]['is_valid'] is False


def test_override_with_official_laps() -> None:
    df_official = pd.DataFrame([
        {'SessionID': 'S1', 'Name': 'Driver A', 'Lap': 1, 'LapTime': '0:59.000'},
        {'SessionID': 'S1', 'Name': 'Driver A', 'Lap': 2, 'LapTimeSeconds': 60.5},
        {'SessionID': 'S1', 'Name': 'Driver A', 'Lap': 3, 'LapTime': '1:02.000', 'LapTimeDeleted': True},
    ])

    laps = [
        {'lap_num': 1, 'lap_time': '1:00.000', 'is_valid': True},
        {'lap_num': 2, 'lap_time': '1:01.000', 'is_valid': True},
        {'lap_num': 3, 'lap_time': '1:02.500', 'is_valid': True},
    ]
    location_handlers._override_with_official_laps(laps, df_official, 'S1', 'Driver A')
    assert (laps[0]['lap_time'], laps[0]['is_valid']) == ('0:59.000', True)
    assert (laps[1]['lap_time'], laps[1]['is_valid']) == ('1:00.500', True)
    assert (laps[2]['lap_time'], laps[2]['is_valid']) == ('1:02.000', False)

    # Case-insensitive + partial driver name fallback
    laps_ci = [{'lap_num': 1, 'lap_time': '1:00.000'}]
    location_handlers._override_with_official_laps(laps_ci, df_official, 'S1', 'driver a')
    assert laps_ci[0]['lap_time'] == '0:59.000'

    laps_partial = [{'lap_num': 1, 'lap_time': '1:00.000'}]
    location_handlers._override_with_official_laps(laps_partial, df_official, 'S1', 'Driver A (Kart 10)')
    assert laps_partial[0]['lap_time'] == '0:59.000'

    # Outlap (lap_num=0) remains invalid while flying laps match official laps 1..2
    laps_outlap = [
        {'lap_num': 0, 'lap_time': '0:55.000', 'is_outlap': True, 'is_valid': False},
        {'lap_num': 1, 'lap_time': '1:00.000', 'is_valid': True},
        {'lap_num': 2, 'lap_time': '1:01.000', 'is_valid': True},
    ]
    location_handlers._override_with_official_laps(laps_outlap, df_official, 'S1', 'Driver A')
    assert laps_outlap[0]['lap_num'] == 0 and laps_outlap[0]['is_outlap'] is True
    assert laps_outlap[0]['is_valid'] is False
    assert (laps_outlap[1]['lap_time'], laps_outlap[1]['is_valid']) == ('0:59.000', True)
    assert (laps_outlap[2]['lap_time'], laps_outlap[2]['is_valid']) == ('1:00.500', True)

    # Shift correlation when only 1 official lap has a recorded time (e.g. outlap is 0.0s)
    df_single_valid = pd.DataFrame([
        {'SessionID': 'S2', 'Name': 'Driver A', 'Lap': 1, 'LapTime': '', 'LapTimeSeconds': 0.0},
        {'SessionID': 'S2', 'Name': 'Driver A', 'Lap': 2, 'LapTime': '1:39.401', 'LapTimeSeconds': 99.401},
    ])
    laps_single = [
        {'lap_num': 0, 'duration': 102.8, 'lap_time': 'Unknown', 'is_outlap': True, 'is_valid': False},
        {'lap_num': 1, 'duration': 99.416, 'lap_time': 'Unknown', 'is_valid': True},
        {'lap_num': 2, 'duration': 8.3, 'lap_time': 'Unknown', 'is_valid': True},
    ]
    location_handlers._override_with_official_laps(laps_single, df_single_valid, 'S2', 'Driver A')
    assert laps_single[0]['is_valid'] is False
    assert (laps_single[1]['lap_num'], laps_single[1]['lap_time'], laps_single[1]['is_valid']) == (
        2, '1:39.401', True
    )
    assert laps_single[2]['is_valid'] is False


def test_compute_lap_segments() -> None:
    base_points = [
        {'dist': 0.0, 'time': 0.0},
        {'dist': 100.0, 'time': 10.0},
        {'dist': 200.0, 'time': 20.0},
        {'dist': 300.0, 'time': 30.0},
    ]
    # 1. End-only turns with wrap-around
    laps_end = [{'points': base_points, 'dists': [0.0, 100.0, 200.0, 300.0], 'times': [0.0, 10.0, 20.0, 30.0]}]
    location_handlers._compute_lap_segments(
        laps_end,
        [150.0, 300.0],
        [{'name': 'T1', 'end': 100.0}, {'name': 'T2', 'end': 200.0}, {'name': 'T3', 'end': 300.0}],
    )
    assert laps_end[0]['sector_times'] == [15.0, 15.0]
    assert laps_end[0]['turn_times'] == [10.0, 10.0, 10.0]

    # 2. Start-based turns with wrap-around
    laps_start = [{'points': base_points, 'dists': [0.0, 100.0, 200.0, 300.0], 'times': [0.0, 10.0, 20.0, 30.0]}]
    location_handlers._compute_lap_segments(
        laps_start,
        [150.0, 300.0],
        [
            {'name': 'T1', 'start': 20.0, 'end': 80.0},
            {'name': 'T2', 'start': 120.0, 'end': 180.0},
            {'name': 'T3', 'start': 220.0, 'end': 280.0},
        ],
    )
    assert laps_start[0]['turn_times'] == [10.0, 10.0, 10.0]

    # 3. Partial lap missing turn boundaries returns 0.0 for uncovered turns
    laps_partial = [{'dists': [50.0, 150.0], 'times': [5.0, 15.0]}]
    location_handlers._compute_lap_segments(
        laps_partial,
        [150.0],
        [{'name': 'T1', 'start': 20.0, 'end': 80.0}, {'name': 'T2', 'start': 200.0, 'end': 250.0}],
    )
    assert laps_partial[0]['turn_times'] == [0.0, 0.0]

    # 4. No turns & empty points
    laps_no_turns = [{'dists': [0.0, 100.0], 'times': [0.0, 10.0]}]
    location_handlers._compute_lap_segments(laps_no_turns, [100.0], [])
    assert laps_no_turns[0]['sector_times'] == [10.0]
    assert laps_no_turns[0]['turn_times'] == []

    laps_empty: list[dict[str, Any]] = [{'dists': [], 'times': []}]
    location_handlers._compute_lap_segments(laps_empty, [100.0], [])
    assert 'sector_times' not in laps_empty[0]


def test_detect_is_outlap() -> None:
    lap1_normal = {'dists': [0.0, 500.0, 1040.0]}
    assert location_handlers._detect_is_outlap({'dists': [117.2, 125.0, 1040.0]}, lap1_normal) is True
    assert location_handlers._detect_is_outlap({'dists': [900.0, 950.0, 1040.0]}, lap1_normal) is True
    assert location_handlers._detect_is_outlap({'dists': [0.0, 500.0, 1040.0]}, lap1_normal) is False
    assert location_handlers._detect_is_outlap({'dists': []}, lap1_normal) is False
    assert location_handlers._detect_is_outlap({'dists': [15.3, 500.0, 1040.0]}, lap1_normal) is False


def test_parse_telemetry_csv(tmp_path: Path) -> None:
    # 1. Old format (Record first, Configuration header)
    old_file = _write_telemetry_csv(
        tmp_path,
        'old.csv',
        driver='Alice Driver',
        header_key='Configuration',
        columns='Record,Time,Latitude,Longitude,Lap',
        rows=[
            '1,2026-03-28T15:29:05.916Z,51.86522138,-1.68510367,1',
            '2,2026-03-28T15:29:06.116Z,51.86523913,-1.68513932,1',
        ],
    )
    laps, cols, drv = location_handlers.parse_telemetry_csv(str(old_file))
    assert drv == 'Alice Driver' and len(laps) == 1
    assert (laps[0]['lap_num'], laps[0]['start_idx'], laps[0]['end_idx']) == (1, 0, 1)
    assert cols == ['Record', 'Time', 'Latitude', 'Longitude', 'Lap']

    # 2. New format (Time first, Driver name) + dummy zero/empty column filtering
    dummy_file = _write_telemetry_csv(
        tmp_path,
        'dummy.csv',
        driver='Katia',
        columns='Time,Latitude,Longitude,Record,Speed,Lap,Yaw Rate,Throttle,Brake,RPS FL,Slip Angle',
        rows=[
            '2026-09-12T08:48:10.600Z,50.933,0.907,1,15.0,1,25.5,0.0,0.0,0.00,',
            '2026-09-12T08:48:10.700Z,50.933,0.907,2,16.0,1,28.2,0.0,0.0,0.00,',
        ],
    )
    _, dummy_cols, drv_d = location_handlers.parse_telemetry_csv(str(dummy_file))
    assert drv_d == 'Katia'
    assert 'Yaw Rate' in dummy_cols and 'Speed' in dummy_cols
    for dropped in ('Throttle', 'Brake', 'RPS FL', 'Slip Angle'):
        assert dropped not in dummy_cols

    # 3. Start-to-start timing across 3 laps (including 1-point final lap -> 'Unknown')
    multi_file = _write_telemetry_csv(
        tmp_path,
        'multi.csv',
        driver='Katia',
        columns='Time,Latitude,Longitude,Record,Lap',
        rows=[
            '2026-08-02T12:30:00.000Z,51.0,-3.0,1,1',
            '2026-08-02T12:30:50.000Z,51.0,-3.0,2,1',
            '2026-08-02T12:30:56.000Z,51.0,-3.0,3,2',
            '2026-08-02T12:31:52.000Z,51.0,-3.0,4,2',
            '2026-08-02T12:31:52.100Z,51.0,-3.0,5,3',
        ],
    )
    laps_m, _, _ = location_handlers.parse_telemetry_csv(str(multi_file))
    assert len(laps_m) == 3
    assert laps_m[0]['lap_time'] == '56.000' and np.isclose(laps_m[0]['duration'], 56.0)
    assert laps_m[1]['lap_time'] == '56.100' and np.isclose(laps_m[1]['duration'], 56.1)
    assert laps_m[2]['lap_time'] == 'Unknown'

    # 3b. Numeric ISO-8601 timezone offsets (+01:00, -05:00) do not drop rows
    tz_file = _write_telemetry_csv(
        tmp_path,
        'tz.csv',
        driver='Katia',
        columns='Time,Latitude,Longitude,Record,Lap',
        rows=[
            '2026-08-02T12:30:00.000+01:00,51.0,-3.0,1,1',
            '2026-08-02T12:30:55.000-05:00,51.0,-3.0,2,1',
        ],
    )
    laps_tz, _, _ = location_handlers.parse_telemetry_csv(str(tz_file))
    assert len(laps_tz) == 1 and np.isclose(laps_tz[0]['duration'], 55.0)

    # 4. Outlap detection & renumbering
    outlap_file = _write_telemetry_csv(
        tmp_path,
        'outlap.csv',
        driver='Alexey',
        columns='Time,Latitude,Longitude,Record,Lap,Lap Distance (m),Speed (km/h)',
        rows=[
            '2026-09-12T11:02:00.000Z,50.934,0.907,1,1,117.2,30.0',
            '2026-09-12T11:02:30.000Z,50.934,0.907,2,1,1040.0,75.0',
            '2026-09-12T11:02:40.000Z,50.934,0.907,3,2,0.0,70.0',
            '2026-09-12T11:03:28.409Z,50.934,0.907,4,2,1040.0,72.0',
            '2026-09-12T11:03:28.500Z,50.934,0.907,5,3,0.0,71.0',
            '2026-09-12T11:04:16.800Z,50.934,0.907,6,3,1040.0,73.0',
        ],
    )
    laps_ol, _, _ = location_handlers.parse_telemetry_csv(str(outlap_file))
    assert len(laps_ol) == 3
    assert (laps_ol[0]['lap_num'], laps_ol[0]['raw_lap_num'], laps_ol[0]['is_outlap'], laps_ol[0]['is_valid']) == (
        0, 1, True, False
    )
    assert np.isclose(laps_ol[0]['duration'], 40.0)
    assert (laps_ol[1]['lap_num'], laps_ol[1]['raw_lap_num'], laps_ol[1]['is_outlap'], laps_ol[1]['is_valid']) == (
        1, 2, False, True
    )
    assert np.isclose(laps_ol[1]['duration'], 48.5)
    assert (laps_ol[2]['lap_num'], laps_ol[2]['raw_lap_num'], laps_ol[2]['is_valid']) == (2, 3, True)

    # 5. Geographic outlier filtering + malformed CSV without blank separator
    outlier_file = _write_telemetry_csv(
        tmp_path,
        'outliers.csv',
        driver='Test Driver',
        header_key='Configuration',
        columns='Record,Time,Latitude,Longitude,Speed,Lap',
        rows=[
            '1,2026-05-23T10:13:00.000Z,83.779642,73.235724,0.0,1',
            '2,2026-05-23T10:13:01.000Z,54.551000,-3.442000,10.0,1',
            '3,2026-05-23T10:13:02.000Z,54.551050,-3.442050,11.0,1',
        ],
    )
    laps_out, _, drv_out = location_handlers.parse_telemetry_csv(str(outlier_file))
    assert drv_out == 'Test Driver' and len(laps_out) == 1
    assert (laps_out[0]['start_idx'], laps_out[0]['end_idx'], len(laps_out[0]['times'])) == (0, 1, 2)

    no_blank = tmp_path / 'no_blank.csv'
    no_blank.write_text('Format,RaceTools CSV\nDriver name,A\n', encoding='utf-8')
    assert location_handlers.parse_telemetry_csv(str(no_blank)) == ([], [], None)


def test_should_smooth_channel_and_smooth_telemetry_data() -> None:
    for ch in (
        'GForceLat', 'GForceLon', 'GForceVert', 'Slide Pct FL',
        'Lat Force FL', 'Lat Force Front', 'Lat Force Rear',
        'Long Force Front', 'Long Force Rear', 'Tyre Load FL',
    ):
        assert location_handlers._should_smooth_channel(ch) is True
    for ch in ('Steering Angle', 'Speed', 'RPS FL'):
        assert location_handlers._should_smooth_channel(ch) is False

    assert np.allclose(location_handlers.smooth_telemetry_data([1.0, 2.0, 3.0, 4.0, 5.0]), [2.0, 2.5, 3.0, 3.5, 4.0])
    smoothed_nan = location_handlers.smooth_telemetry_data([1.0, 2.0, np.nan, 4.0, 5.0])
    assert np.isclose(smoothed_nan[0], 1.5)
    assert np.isclose(smoothed_nan[1], 7.0 / 3.0)
    assert np.isnan(smoothed_nan[2])
    assert np.isclose(smoothed_nan[3], 11.0 / 3.0)
    assert np.isclose(smoothed_nan[4], 4.5)


def test_parse_session_urls_and_report_session_params() -> None:
    assert location_handlers.parse_session_urls('') == []
    assert location_handlers.parse_session_urls('https://brbrdb.brbrkitten.com/telemetry/report/foo') == []

    text = (
        'Check:\n'
        'https://brbrdb.brbrkitten.com/session/club100_south/cadet_lw/2026-09-12/Lydd/'
        '15_12_race_13_cadet_lightweight_south_c_final\n'
        'and /session/club100_south/cadet_lw/2026-09-12/Lydd/'
        '12_14_race_3_cadet_lightweight_south_group_2_qualifying?param=1\n'
        'https://brbrdb.brbrkitten.com/telemetry/kartsim/'
        'iame_waterswift_restricted_cadet_uk/2026-10-03/Whilton%20Mill\n'
        'https://brbrdb.brbrkitten.com/telemetry/kartsim/'
        'iame_waterswift_restricted_cadet_uk/2026-10-03/Whilton%20Mill?session_id=sess1,sess2\n'
    )
    parsed = location_handlers.parse_session_urls(text)
    assert len(parsed) == 5
    assert parsed[0]['league'] == 'club100_south' and parsed[0]['track'] == 'Lydd'
    assert parsed[0]['session_id'] == '15_12_race_13_cadet_lightweight_south_c_final'
    assert parsed[1]['session_id'] == '12_14_race_3_cadet_lightweight_south_group_2_qualifying'
    assert parsed[2]['track'] == 'Whilton Mill' and parsed[2]['session_id'] is None
    assert (parsed[3]['session_id'], parsed[4]['session_id']) == ('sess1', 'sess2')

    # _resolve_report_session_params
    assert location_handlers._resolve_report_session_params({}) == []
    direct = location_handlers._resolve_report_session_params({
        'sessions': [
            'https://brbrdb.brbrkitten.com/session/lg/cls/2026-09-12/Lydd/race_1',
            'lg2/cls2/2026-09-12/Lydd/race_2',
        ]
    })
    assert direct == ['lg/cls/2026-09-12/Lydd/race_1', 'lg2/cls2/2026-09-12/Lydd/race_2']

    s1 = _make_session('r1', league='club100', class_name=['cadet'], date='2026-09-12', track_name='Lydd')
    s2 = _make_session('r2', league='club100_south', class_name=['cadet_lw'], date='2026-09-12', track_name='Lydd')
    with patch('location_handlers.db.find_sessions', return_value=[s1, s2]):
        multi = location_handlers._resolve_report_session_params(
            {'session_id': 'r1,r2', 'track': 'Lydd', 'date': '2026-09-12'}
        )
        assert multi == ['club100/cadet/2026-09-12/Lydd/r1', 'club100_south/cadet_lw/2026-09-12/Lydd/r2']

    s1_same = _make_session('r1', league='club100', class_name=['cadet'], date='2026-09-12', track_name='Lydd')
    s2_same = _make_session('r2', league='club100', class_name=['cadet'], date='2026-09-12', track_name='Lydd')
    with patch('location_handlers.db.find_sessions', return_value=[s1_same, s2_same]):
        assert location_handlers._resolve_report_session_params(
            {'session_id': 'r1,r2', 'track': 'Lydd', 'date': '2026-09-12'}
        ) == []


def test_resolve_target_driver_stem(tmp_path: Path) -> None:
    _, tel_dir = _make_telemetry_dir(tmp_path)
    assert location_handlers._resolve_target_driver_stem(str(tel_dir), [], 'S1') is None

    _write_telemetry_csv(tel_dir, 'S1_coach.csv', driver='Coach')
    _write_telemetry_csv(tel_dir, 'S1_katia.csv', driver='Katia')
    sessions = [_make_session('S1')]

    with patch('location_handlers.plot_handlers.get_hero_names', return_value=['Katia']):
        assert location_handlers._resolve_target_driver_stem(
            str(tel_dir), sessions, 'S1', csv_file_param='S1_coach.csv'
        ) == 'S1_coach'
        assert location_handlers._resolve_target_driver_stem(str(tel_dir), sessions, 'S1_coach') == 'S1_coach'
        assert location_handlers._resolve_target_driver_stem(
            str(tel_dir), sessions, 'S1', driver_param='Coach'
        ) == 'S1_coach'
        assert location_handlers._resolve_target_driver_stem(str(tel_dir), sessions, 'S1') == 'S1_katia'

    with patch('location_handlers.plot_handlers.get_hero_names', return_value=[]):
        assert location_handlers._resolve_target_driver_stem(str(tel_dir), sessions, 'S1') in {'S1_coach', 'S1_katia'}
        assert location_handlers._resolve_target_driver_stem(str(tel_dir), sessions, 'nonexistent') is None
        for arbitrary in ('a', '_', 'coach'):
            assert location_handlers._resolve_target_driver_stem(str(tel_dir), sessions, arbitrary) is None
        assert location_handlers._resolve_target_driver_stem(str(tel_dir), sessions, 'nonexistent') is None


# ---------------------------------------------------------------------------
# 2. Telemetry Data API Tests
# ---------------------------------------------------------------------------


def test_get_track_points_filtering_and_disambiguation(tmp_path: Path) -> None:
    client = _location_client()
    meeting_dir, tel_dir = _make_telemetry_dir(tmp_path)

    _write_telemetry_csv(
        tel_dir,
        '14_59_practice_driver_a.csv',
        driver='Driver A',
        columns='Record,Time,Latitude,Longitude,Speed,Lap,Yaw Rate,Pitch Rate,Roll Rate',
        rows=[
            '1,2026-08-29T14:59:00.000Z,51.864398,-1.684073,15.0,1,25.500,-1.200,0.800',
            '2,2026-08-29T14:59:00.100Z,51.864400,-1.684070,16.0,1,28.200,-1.150,0.850',
        ],
    )
    _write_telemetry_csv(
        tel_dir,
        '18_43_practice_kartsim_coach_rs.csv',
        driver='KartSim Coach RS',
        columns='Record,Time,Latitude,Longitude,Lap Distance,Lap',
        rows=['1,2026-11-05T18:43:00Z,50.0,-1.0,10.0,1'],
    )
    _write_telemetry_csv(
        tel_dir,
        '18_43_practice_katia_guseinova.csv',
        driver='Katia Guseinova',
        columns='Record,Time,Latitude,Longitude,Lap Distance,Lap',
        rows=['1,2026-11-05T18:43:00Z,50.0,-1.0,10.0,1'],
    )

    s_dry = _make_session('14_59_practice', meeting_dir=str(meeting_dir), track_conditions='Dry')
    s_multi = _make_session('18_43_practice', meeting_dir=str(meeting_dir), session_name='18:43 Practice')

    # Missing required params -> 400
    assert client.get('/api/telemetry?league=kartsim&class_name=X30&date=2026-05-10').status_code == 400

    # Track conditions filter + gyro columns exposed
    def _find_cond(**kwargs: Any) -> list[MagicMock]:
        return [s_dry] if kwargs.get('track_conditions') == 'Dry' else [s_dry, s_multi]

    with (
        patch('location_handlers.db.find_sessions', side_effect=_find_cond),
        patch('location_handlers.db.load', return_value=pd.DataFrame()),
        patch('location_handlers.db.get_track', return_value={'sector_end': [], 'turns': []}),
        patch('location_handlers.plot_handlers.get_hero_names', return_value=[]),
    ):
        resp_cond = client.get(
            '/api/telemetry?league=kartsim&class_name=cadet&date=2026-08-29&track=Clay%20Pigeon&track_conditions=Dry'
        )
        assert resp_cond.status_code == 200
        d_cond = resp_cond.get_json()
        assert len(d_cond) == 1 and d_cond[0]['session_id'] == '14_59_practice'
        for col in ('Yaw Rate', 'Pitch Rate', 'Roll Rate'):
            assert col in d_cond[0]['columns']

        # Non-matching session_id -> []
        resp_none = client.get(
            '/api/telemetry?league=kartsim&class_name=cadet&date=2026-08-29&track=Clay%20Pigeon&session_id=nope'
        )
        assert resp_none.status_code == 200 and resp_none.get_json() == []

        # Comma-separated session_id filter
        resp_both = client.get(
            '/api/telemetry?league=kartsim&class_name=cadet&date=2026-08-29'
            '&track=Clay%20Pigeon&session_id=14_59_practice,other'
        )
        assert resp_both.status_code == 200 and len(resp_both.get_json()) == 1

    # Track alias fallback ('Whilton Mill International' -> 'Whilton Mill')
    wm_track = {'track_name': 'Whilton Mill', 'sector_end': [], 'turns': []}
    with (
        patch('location_handlers.db.get_track', return_value=wm_track),
        patch(
            'location_handlers.db.find_sessions',
            side_effect=lambda **kw: [s_dry] if kw.get('track') == 'Whilton Mill' else [],
        ),
        patch('location_handlers.db.load', return_value=pd.DataFrame()),
        patch('location_handlers.plot_handlers.get_hero_names', return_value=[]),
    ):
        resp_alias = client.get(
            '/api/telemetry?league=kartsim&class_name=cadet&date=2026-09-27&track=Whilton%20Mill%20International'
        )
        assert resp_alias.status_code == 200 and resp_alias.get_json()[0]['session_id'] == '14_59_practice'

    # Multi-driver disambiguation for same SessionID
    with (
        patch('location_handlers.db.find_sessions', return_value=[s_multi]),
        patch('location_handlers.db.load', return_value=pd.DataFrame()),
        patch('location_handlers.db.get_track', return_value=wm_track),
        patch('location_handlers.plot_handlers.get_hero_names', return_value=['KartSim Coach RS', 'Katia Guseinova']),
    ):
        resp_dis = client.get(
            '/api/telemetry?league=kartsim&class_name=cadet&date=2026-11-05'
            '&track=Whilton%20Mill&session_id=18_43_practice'
        )
        assert resp_dis.status_code == 200
        items = resp_dis.get_json()
        assert len(items) == 2
        by_drv = {it['driver_name']: it for it in items}
        assert by_drv['KartSim Coach RS']['session_id'] == '18_43_practice_kartsim_coach_rs'
        assert by_drv['KartSim Coach RS']['session_name'] == '18:43 Practice (KartSim Coach RS)'
        assert by_drv['Katia Guseinova']['session_id'] == '18_43_practice_katia_guseinova'
        assert by_drv['Katia Guseinova']['session_name'] == '18:43 Practice (Katia Guseinova)'


def test_get_track_points_multi_meeting(tmp_path: Path) -> None:
    client = _location_client()
    m1, t1 = _make_telemetry_dir(tmp_path, 'm1')
    m2, t2 = _make_telemetry_dir(tmp_path, 'm2')
    _write_telemetry_csv(t1, 'race_1.csv')
    _write_telemetry_csv(t2, 'race_2.csv')

    s1 = _make_session('race_1', meeting_dir=str(m1), session_name='Race 1')
    s2 = _make_session('race_2', meeting_dir=str(m2), session_name='Race 2')

    # Missing track param with session list -> 400
    assert client.get('/api/telemetry?session=club100/cadet/2026-09-12/Lydd/race_1').status_code == 400

    with (
        patch(
            'location_handlers.db.find_sessions',
            side_effect=lambda **kw: [s1] if kw.get('leagues') == 'club100_south' else [s2],
        ),
        patch('location_handlers.db.load', return_value=pd.DataFrame()),
        patch('location_handlers.db.get_track', return_value={'sector_end': [], 'turns': []}),
        patch('location_handlers.plot_handlers.get_hero_names', return_value=[]),
    ):
        resp = client.get(
            '/api/telemetry?track=Lydd'
            '&session=club100_south/cadet_lw/2026-09-12/Lydd/race_1'
            '&session=club100/cadet/2026-09-12/Lydd/race_2'
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert [d['session_id'] for d in data] == [
            'club100_south/cadet_lw/2026-09-12/Lydd/race_1',
            'club100/cadet/2026-09-12/Lydd/race_2',
        ]


def test_get_telemetry_channel_decoding_smoothing_and_brotli(tmp_path: Path) -> None:
    client = _location_client()
    meeting_dir, tel_dir = _make_telemetry_dir(tmp_path)
    s1 = _make_session('S1', meeting_dir=str(meeting_dir))
    base_url = '/api/telemetry/channel?class_name=X30&date=2026-05-10&track=Rowrah'

    with (
        patch('location_handlers.db.find_sessions', return_value=[s1]),
        patch('location_handlers.db.get_track', return_value={}),
    ):
        # 1. Float channel + NaN preservation + always Brotli regardless of Accept-Encoding
        _write_telemetry_csv(
            tel_dir,
            'S1_steer.csv',
            columns='Time,Latitude,Longitude,Record,Lap,Steering Wheel Angle (deg)',
            rows=[
                '2026-06-10T17:02:32.427Z,51.86439811,-1.68407354,1,1,12.5',
                '2026-06-10T17:02:32.436Z,51.86439811,-1.68407354,2,1,',
                '2026-06-10T17:02:32.445Z,51.86439811,-1.68407354,3,1,14.2',
            ],
        )
        for accept in ('br, gzip', 'identity'):
            resp = client.get(
                f'{base_url}&session_id=S1_steer.csv&league=kartsim&channel=Steering Wheel Angle (deg)',
                headers={'Accept-Encoding': accept},
            )
            assert resp.status_code == 200 and resp.headers.get('Content-Encoding') == 'br'
            _, _, vals = _decode_channel_payload(resp.data)
            assert len(vals) == 3 and np.isclose(vals[0], 12.5, atol=1e-5)
            assert np.isnan(vals[1]) and np.isclose(vals[2], 14.2, atol=1e-5)

        # 2. Speed m/s -> km/h conversion + gyro channels
        _write_telemetry_csv(
            tel_dir,
            'S1_gyro.csv',
            columns='Time,Latitude,Longitude,Record,Lap,Speed,Yaw Rate,Pitch Rate,Roll Rate',
            rows=[
                '2026-06-10T17:02:32.427Z,51.86439811,-1.68407354,1,1,10.0,25.500,-1.200,0.800',
                '2026-06-10T17:02:32.436Z,51.86439811,-1.68407354,2,1,20.0,28.200,-1.150,0.850',
            ],
        )
        for ch, expected in [
            ('Speed', [36.0, 72.0]),
            ('Yaw Rate', [25.5, 28.2]),
            ('Pitch Rate', [-1.2, -1.15]),
            ('Roll Rate', [0.8, 0.85]),
        ]:
            resp = client.get(f'{base_url}&session_id=S1_gyro.csv&league=kartsim&channel={ch}')
            assert resp.status_code == 200
            _, _, vals = _decode_channel_payload(resp.data)
            assert np.allclose(vals, expected, atol=1e-3)

        # 3. Smoothing applied for kartsim, skipped for non-kartsim
        _write_telemetry_csv(
            tel_dir,
            'S1_gforce.csv',
            columns='Time,Latitude,Longitude,Record,Lap,GForceLat',
            rows=[
                f'2026-06-10T17:02:32.4{i}7Z,51.86439811,-1.68407354,{i + 1},1,{float(i + 1)}'
                for i in range(5)
            ],
        )
        resp_sm = client.get(f'{base_url}&session_id=S1_gforce.csv&league=kartsim&channel=GForceLat')
        assert np.allclose(_decode_channel_payload(resp_sm.data)[2], [2.0, 2.5, 3.0, 3.5, 4.0], atol=1e-5)
        resp_raw = client.get(f'{base_url}&session_id=S1_gforce.csv&league=other_league&channel=GForceLat')
        assert np.allclose(_decode_channel_payload(resp_raw.data)[2], [1.0, 2.0, 3.0, 4.0, 5.0], atol=1e-5)


def test_get_telemetry_channel_driver_resolution_and_multi_meeting(tmp_path: Path) -> None:
    client = _location_client()
    meeting_dir, tel_dir = _make_telemetry_dir(tmp_path)

    _write_telemetry_csv(
        tel_dir,
        'S1_kartsim_coach_rs.csv',
        driver='KartSim Coach RS',
        columns='Time,Latitude,Longitude,Record,Lap,Speed',
        rows=['2026-06-10T17:02:32.427Z,52.0,-1.0,1,1,0.0', '2026-06-10T17:02:32.436Z,52.0,-1.0,2,1,0.0'],
    )
    _write_telemetry_csv(
        tel_dir,
        'S1_katia_guseinova.csv',
        driver='Katia Guseinova',
        columns='Time,Latitude,Longitude,Record,Lap,Speed',
        rows=['2026-06-10T17:02:32.427Z,52.1,-1.2,1,1,25.0', '2026-06-10T17:02:32.436Z,52.1,-1.2,2,1,30.0'],
    )

    s1 = _make_session('S1', meeting_dir=str(meeting_dir))
    base_url = '/api/telemetry/channel?league=kartsim&class_name=X30&date=2026-05-10&track=Rowrah'

    with (
        patch('location_handlers.db.find_sessions', return_value=[s1]),
        patch('location_handlers.db.get_track', return_value={'sector_end': [], 'turns': []}),
    ):
        # 1. hero_pilot cookie
        client.set_cookie('hero_pilot', 'Katia Guseinova')
        resp_hero = client.get(f'{base_url}&session_id=S1&channel=Speed')
        assert resp_hero.status_code == 200
        assert np.allclose(_decode_channel_payload(resp_hero.data)[2], [90.0, 108.0], atol=1e-5)

        # 2. csv_file param
        client.delete_cookie('hero_pilot')
        resp_csv = client.get(f'{base_url}&session_id=S1&csv_file=S1_katia_guseinova.csv&channel=Speed')
        assert np.allclose(_decode_channel_payload(resp_csv.data)[2], [90.0, 108.0], atol=1e-5)

        # 3. driver param
        resp_drv = client.get(f'{base_url}&session_id=S1&driver=KartSim%20Coach%20RS&channel=Speed')
        assert np.allclose(_decode_channel_payload(resp_drv.data)[2], [0.0, 0.0], atol=1e-5)

        # 4. Disambiguated session_id
        resp_dis = client.get(f'{base_url}&session_id=S1_katia_guseinova&channel=Speed')
        assert np.allclose(_decode_channel_payload(resp_dis.data)[2], [90.0, 108.0], atol=1e-5)

        # 5. Composite 5-part multi-meeting session_id + track alias resolution
        resp_comp = client.get(
            '/api/telemetry/channel?session_id=club100_south/cadet_lw/2026-09-12/Lydd/S1_katia_guseinova&channel=Speed'
        )
        assert resp_comp.status_code == 200 and resp_comp.mimetype == 'application/octet-stream'

    with (
        patch('location_handlers.db.get_track', return_value={'track_name': 'Rowrah'}),
        patch(
            'location_handlers.db.find_sessions',
            side_effect=lambda **kw: [s1] if kw.get('track') == 'Rowrah' else [],
        ),
    ):
        resp_alias = client.get(
            '/api/telemetry/channel?league=kartsim&class_name=X30&date=2026-05-10'
            '&track=Rowrah%20Short&session_id=S1_katia_guseinova&channel=Speed'
        )
        assert resp_alias.status_code == 200
        assert np.allclose(_decode_channel_payload(resp_alias.data)[2], [90.0, 108.0], atol=1e-5)


def test_telemetry_apis_security_and_errors(tmp_path: Path) -> None:
    client = _location_client()
    meeting_dir, tel_dir = _make_telemetry_dir(tmp_path)
    _write_telemetry_csv(tel_dir, 'S1_hero_a.csv', driver='Alexey')
    s1 = _make_session('S1', meeting_dir=str(meeting_dir))

    # 1. Restricted see_telemetry -> 403 across all three API endpoints
    with patch('auth.get_current_acl', return_value={'see_telemetry': False}):
        assert client.get(
            '/api/telemetry?league=kartsim&class_name=X30&date=2026-05-10&track=Rowrah'
        ).status_code == 403
        assert client.get(
            '/api/telemetry/channel?league=kartsim&class_name=X30&date=2026-05-10&track=Rowrah'
            '&session_id=S1_hero_a.csv&channel=Time'
        ).status_code == 403
        assert client.get(
            '/api/telemetry/export_csv?league=kartsim&class_name=X30&date=2026-05-10&track=Rowrah'
            '&session_id=S1_hero_a.csv'
        ).status_code == 403

    # 2. Driver-level ACL restriction enforced inside location_handlers -> 403 JSON
    with (
        patch('auth.get_current_acl', return_value={'see_telemetry': {'leagues': ['kartsim'], 'drivers': ['Other']}}),
        patch('location_handlers.db.find_sessions', return_value=[s1]),
    ):
        resp_drv_ch = client.get(
            '/api/telemetry/channel?league=kartsim&class_name=X30&date=2026-05-10&track=Rowrah'
            '&session_id=S1_hero_a&channel=Time'
        )
        assert resp_drv_ch.status_code == 403
        assert 'restricted' in resp_drv_ch.get_json()['error']

    # 3. Path traversal -> 403, missing params -> 400, missing session / dir -> 404
    with patch('location_handlers.db.find_sessions', return_value=[s1]):
        resp_trav = client.get(
            '/api/telemetry/channel?league=kartsim&class_name=X30&date=2026-05-10&track=Rowrah'
            '&session_id=../secrets.txt&channel=Time'
        )
        assert resp_trav.status_code == 403
        assert 'Unauthorized or invalid session ID' in resp_trav.get_json()['error']

    assert client.get('/api/telemetry/channel?league=kartsim').status_code == 400
    with patch('location_handlers.db.find_sessions', return_value=[]):
        assert client.get(
            '/api/telemetry/channel?league=kartsim&class_name=X30&date=2026-05-10&track=Rowrah'
            '&session_id=S1&channel=Time'
        ).status_code == 404
    empty_meeting = tmp_path / 'empty_meeting'
    empty_meeting.mkdir()
    empty_sess = _make_session('S1', meeting_dir=str(empty_meeting))
    with patch('location_handlers.db.find_sessions', return_value=[empty_sess]):
        assert client.get(
            '/api/telemetry/channel?league=kartsim&class_name=X30&date=2026-05-10&track=Rowrah'
            '&session_id=S1&channel=Time'
        ).status_code == 404


def test_export_telemetry_csv_route(tmp_path: Path) -> None:
    client = _location_client()
    meeting_dir, tel_dir = _make_telemetry_dir(tmp_path)
    _write_telemetry_csv(
        tel_dir,
        'S1_driver_a.csv',
        driver='Driver A',
        columns='Time,Latitude,Longitude,Speed,Lap',
        rows=['2026-08-29T14:59:00Z,50.0,-1.0,15.0,1'],
    )
    s1 = _make_session('S1', meeting_dir=str(meeting_dir))

    assert client.get('/api/telemetry/export_csv?league=kartsim').status_code == 400

    with (
        patch('location_handlers.db.find_sessions', return_value=[s1]),
        patch('location_handlers.db.get_track', return_value={}),
    ):
        resp = client.get(
            '/api/telemetry/export_csv?league=kartsim&class_name=cadet&date=2026-08-29&track=Rowrah&session_id=S1'
        )
        assert resp.status_code == 200
        assert resp.mimetype == 'text/csv'
        assert 'S1_driver_a.csv' in resp.headers.get('Content-Disposition', '')
        assert 'Driver A' in resp.data.decode('utf-8')

        resp_comp = client.get(
            '/api/telemetry/export_csv?session_id=kartsim/cadet/2026-08-29/Rowrah/S1'
        )
        assert resp_comp.status_code == 200

        assert client.get(
            '/api/telemetry/export_csv?league=kartsim&class_name=cadet&date=2026-08-29&track=Rowrah&session_id=../bad'
        ).status_code == 403

    with (
        patch('location_handlers.db.get_track', return_value={'track_name': 'Rowrah'}),
        patch(
            'location_handlers.db.find_sessions',
            side_effect=lambda **kw: [s1] if kw.get('track') == 'Rowrah' else [],
        ),
    ):
        resp_exp_alias = client.get(
            '/api/telemetry/export_csv?league=kartsim&class_name=cadet'
            '&date=2026-08-29&track=Rowrah%20Alt&session_id=S1'
        )
        assert resp_exp_alias.status_code == 200 and 'Driver A' in resp_exp_alias.data.decode('utf-8')

    with patch('location_handlers.db.find_sessions', return_value=[]):
        assert client.get(
            '/api/telemetry/export_csv?league=kartsim&class_name=cadet&date=2026-08-29&track=Rowrah&session_id=S1'
        ).status_code == 404


def test_get_track_data_and_progression() -> None:
    client = _location_client()

    # /api/track_data
    assert client.get('/api/track_data').status_code == 400
    with patch('location_handlers.db.get_track', return_value=None):
        assert client.get('/api/track_data?track=Unknown').status_code == 404
    with patch('location_handlers.db.get_track', return_value={'track_name': 'Lydd', 'lap_length': 1040.0}):
        resp_td = client.get('/api/track_data?track=Lydd')
        assert resp_td.status_code == 200 and resp_td.get_json()['lap_length'] == 1040.0

    # /api/track_progression
    assert client.get('/api/track_progression').status_code == 400
    s_dry_1 = _make_session('s1', date='2026-07-22', meeting_dir='/tmp/m1', track_conditions='Dry')
    s_dry_2 = _make_session('s2', date='2026-07-29', meeting_dir='/tmp/m2', track_conditions='Dry')
    s_damp_2 = _make_session('s3', date='2026-07-29', meeting_dir='/tmp/m2', track_conditions='Damp')

    progression_df = pd.DataFrame([
        # 2026-07-22 Dry (Practice: Lap 1 excluded from pace, Lap 2 & 3 valid, Lap 4 deleted)
        {
            'SessionID': 's1', 'SessionName': 'Practice 1', 'Name': 'Alice',
            'Date': '2026-07-22', 'Lap': 1, 'LapTimeSeconds': 55.0,
            'LapTimeDeleted': False, 'TrackConditions': 'Dry',
        },
        {
            'SessionID': 's1', 'SessionName': 'Practice 1', 'Name': 'Alice',
            'Date': '2026-07-22', 'Lap': 2, 'LapTimeSeconds': 49.0,
            'LapTimeDeleted': False, 'TrackConditions': 'Dry',
        },
        {
            'SessionID': 's1', 'SessionName': 'Practice 1', 'Name': 'Alice',
            'Date': '2026-07-22', 'Lap': 3, 'LapTimeSeconds': 51.0,
            'LapTimeDeleted': False, 'TrackConditions': 'Dry',
        },
        {
            'SessionID': 's1', 'SessionName': 'Practice 1', 'Name': 'Alice',
            'Date': '2026-07-22', 'Lap': 4, 'LapTimeSeconds': 47.0,
            'LapTimeDeleted': True, 'TrackConditions': 'Dry',
        },
        # 2026-07-29 Dry (Final: Lap 1 included in pace)
        {
            'SessionID': 's2', 'SessionName': 'Final', 'Name': 'Alice',
            'Date': '2026-07-29', 'Lap': 1, 'LapTimeSeconds': 48.0,
            'LapTimeDeleted': False, 'TrackConditions': 'Dry',
        },
        {
            'SessionID': 's2', 'SessionName': 'Final', 'Name': 'Alice',
            'Date': '2026-07-29', 'Lap': 2, 'LapTimeSeconds': 47.0,
            'LapTimeDeleted': False, 'TrackConditions': 'Dry',
        },
        # 2026-07-29 Damp
        {
            'SessionID': 's3', 'SessionName': 'Heat 1', 'Name': 'Alice',
            'Date': '2026-07-29', 'Lap': 1, 'LapTimeSeconds': 53.5,
            'LapTimeDeleted': False, 'TrackConditions': 'Damp',
        },
    ])

    def _fake_has_telemetry(meeting_dir: str) -> bool:
        return meeting_dir == '/tmp/m2'

    with patch('location_handlers.db.get_track', return_value={'track_name': 'Dunkeswell'}), \
         patch('location_handlers.db.find_sessions', return_value=[s_damp_2, s_dry_1, s_dry_2]), \
         patch('location_handlers.db.load', return_value=progression_df), \
         patch('location_handlers.db.has_telemetry', side_effect=_fake_has_telemetry):
        res = client.get('/api/track_progression?league=kartsim&class_name=iame&track=Dunkeswell&date=2026-07-29')
        assert res.status_code == 200
        payload = res.get_json()
        assert payload['track'] == 'Dunkeswell'
        assert payload['current_date'] == '2026-07-29'
        plots = payload['plots']
        assert [p['condition'] for p in plots] == ['Dry', 'Damp']
        assert 'Dry Conditions' in plots[0]['title'] and 'Damp Conditions' in plots[1]['title']
        assert plots[0]['ymin'] < plots[0]['ymax']
        assert plots[0]['best_lap'] == 47.0

        dry_dates = plots[0]['dates']
        assert [d['date'] for d in dry_dates] == ['2026-07-22', '2026-07-29']
        # 2026-07-22 has no telemetry -> meeting_view URL, single condition
        assert dry_dates[0]['has_telemetry'] is False
        assert dry_dates[0]['is_current'] is False
        assert dry_dates[0]['url'].startswith('/meeting/kartsim/iame/2026-07-22/Dunkeswell')
        assert dry_dates[0]['best_lap'] == 49.0  # deleted 47.0 ignored
        assert dry_dates[0]['pace'] == 50.0  # (49 + 51) / 2, Lap 1 practice & deleted Lap 4 excluded
        assert dry_dates[0]['lap_count'] == 3
        assert any(lap.get('deleted') is True and lap['t'] == 47.0 for lap in dry_dates[0]['laps'])

        # 2026-07-29 has telemetry and multiple conditions -> telemetry_view with track_conditions
        assert dry_dates[1]['has_telemetry'] is True
        assert dry_dates[1]['is_current'] is True
        assert dry_dates[1]['url'].startswith('/telemetry/kartsim/iame/2026-07-29/Dunkeswell')
        assert 'track_conditions=Dry' in dry_dates[1]['url']
        assert dry_dates[1]['best_lap'] == 47.0
        assert dry_dates[1]['pace'] == 47.5  # Final includes Lap 1

    # Single condition on a date omits redundant track_conditions query param
    with patch('location_handlers.db.get_track', return_value=None), \
         patch('location_handlers.db.find_sessions', return_value=[s_dry_2]), \
         patch('location_handlers.db.load', return_value=progression_df[progression_df['Date'] == '2026-07-29']), \
         patch('location_handlers.db.has_telemetry', return_value=True):
        res_single = client.get('/api/track_progression?league=kartsim&class_name=iame&track=Dunkeswell')
        assert res_single.status_code == 200
        single_url = res_single.get_json()['plots'][0]['dates'][0]['url']
        assert single_url.startswith('/telemetry/kartsim/iame/2026-07-29/Dunkeswell')
        assert 'track_conditions=' not in single_url

    # Empty data returns empty plots list
    with patch('location_handlers.db.get_track', return_value=None), \
         patch('location_handlers.db.find_sessions', return_value=[]), \
         patch('location_handlers.db.load', return_value=pd.DataFrame()):
        res_all = client.get('/api/track_progression?league=kartsim&class_name=iame&track=Dunkeswell')
        assert res_all.status_code == 200
        assert res_all.get_json()['plots'] == []

    with patch('auth.get_current_acl', return_value={'see_telemetry': ['rotax']}):
        assert client.get('/api/track_progression?league=kartsim&class_name=iame&track=Dunkeswell').status_code == 403


# ---------------------------------------------------------------------------
# 3. Telemetry Views, Launcher & Report Routes
# ---------------------------------------------------------------------------


def test_telemetry_meeting_and_track_views(tmp_path: Path) -> None:
    client = _location_client()
    meeting_dir, tel_dir = _make_telemetry_dir(tmp_path)

    _write_telemetry_csv(tel_dir, '10_00_practice_driver_b.csv', driver='Driver B')
    _write_telemetry_csv(tel_dir, '13_00_practice_katia_guseinova.csv', driver='Katia Guseinova')
    _write_telemetry_csv(tel_dir, '14_59_practice.csv', driver='Alice')
    _write_telemetry_csv(tel_dir, '18_09_practice.csv', driver='Alice')

    s1 = _make_session(
        '10_00_practice', meeting_dir=str(meeting_dir),
        session_name='10:00 Practice', session_start_datetime='2026-11-10 10:00',
    )
    s2 = _make_session(
        '13_00_practice', meeting_dir=str(meeting_dir),
        session_name='13:00 Practice', session_start_datetime='2026-11-10 13:00',
    )
    s3 = _make_session(
        '14_59_practice', meeting_dir=str(meeting_dir),
        session_name='Practice', session_start_datetime='2026-08-29 14:59', track_conditions='Dry',
    )
    s4 = _make_session(
        '18_09_practice', meeting_dir=str(meeting_dir),
        session_name='Practice', session_start_datetime='2026-08-29 18:09',
    )

    with patch('auth.get_current_acl', return_value={'see_telemetry': False}):
        assert client.get('/telemetry/kartsim/cadet/2026-08-29/Clay%20Pigeon').status_code == 403

    with (
        patch('location_handlers.db.find_sessions', return_value=[s3, s4]),
        patch('location_handlers.db.load', return_value=pd.DataFrame()),
        patch('location_handlers.db.load_penalties', return_value=pd.DataFrame()),
        patch('location_handlers.db.list_meetings', return_value=[]),
        patch('location_handlers.db.has_telemetry', return_value=True),
        patch('location_handlers.plot_handlers.get_hero_names', return_value=[]),
    ):
        resp_sel = client.get('/telemetry/kartsim/cadet/2026-08-29/Clay%20Pigeon')
        assert resp_sel.status_code == 200
        html = resp_sel.data.decode('utf-8')
        assert '14:59 Practice' in html and '18:09 Practice' in html

    # Hero filtering hides non-hero sessions
    with (
        patch('location_handlers.db.find_sessions', return_value=[s1, s2]),
        patch('location_handlers.db.load', return_value=pd.DataFrame()),
        patch('location_handlers.db.load_penalties', return_value=pd.DataFrame()),
        patch('location_handlers.db.list_meetings', return_value=[]),
        patch('location_handlers.db.has_telemetry', return_value=True),
        patch('location_handlers.plot_handlers.get_hero_names', return_value=['Katia Guseinova']),
    ):
        resp_hero = client.get('/telemetry/kartsim/cadet/2026-11-10/Willow%20Springs%20Reverse')
        html_hero = resp_hero.data.decode('utf-8')
        assert resp_hero.status_code == 200
        assert '13:00 Practice' in html_hero and '10:00 Practice' not in html_hero

    # track_conditions query filter
    with (
        patch(
            'location_handlers.db.find_sessions',
            side_effect=lambda **kw: [s3] if kw.get('track_conditions') == 'Dry' else [],
        ),
        patch('location_handlers.db.load', return_value=pd.DataFrame()),
        patch('location_handlers.db.load_penalties', return_value=pd.DataFrame()),
        patch('location_handlers.db.list_meetings', return_value=[]),
        patch('location_handlers.db.has_telemetry', return_value=True),
        patch('location_handlers.plot_handlers.get_hero_names', return_value=[]),
    ):
        resp_cond = client.get('/telemetry/kartsim/cadet/2026-08-29/Clay%20Pigeon?track_conditions=Dry')
        assert resp_cond.status_code == 200 and 'track_conditions=Dry' in resp_cond.data.decode('utf-8')

    # Track alias 302 redirect (including conflicting query keys & pre-ACL guard) + 404 when no sessions exist
    with (
        patch('location_handlers.db.get_track', return_value={'track_name': 'Whilton Mill'}),
        patch('location_handlers.db.find_sessions', return_value=[]),
    ):
        resp_redir = client.get(
            '/telemetry/kartsim/cadet/2026-09-27/Whilton%20Mill%20International?track=ignored&session_id=s1'
        )
        assert resp_redir.status_code == 302
        assert resp_redir.headers['Location'] == '/telemetry/kartsim/cadet/2026-09-27/Whilton%20Mill?session_id=s1'

        with patch('auth.get_current_acl', return_value={'see_telemetry': ['rotax']}):
            assert client.get('/telemetry/kartsim/cadet/2026-09-27/Whilton%20Mill%20International').status_code == 403

        assert client.get('/telemetry/kartsim/cadet/2026-09-27/Whilton%20Mill').status_code == 404

    # Track view (/telemetry/<track>) with multi-meeting sessions and empty redirect
    assert client.get('/telemetry/Lydd').status_code == 302

    r1 = _make_session('race_1', session_name='Race 1', session_start_datetime='2026-09-12T12:00:00')
    r2 = _make_session('race_2', session_name='Race 2', session_start_datetime='2026-09-12T14:00:00')
    with (
        patch(
            'location_handlers.db.find_sessions',
            side_effect=lambda **kw: [r1] if kw.get('leagues') == 'club100_south' else [r2],
        ),
        patch('location_handlers.db.list_meetings', return_value=[]),
    ):
        resp_tv = client.get(
            '/telemetry/Lydd'
            '?session=club100_south/cadet_lw/2026-09-12/Lydd/race_1'
            '&session=club100/cadet/2026-09-12/Lydd/race_2'
        )
        assert resp_tv.status_code == 200
        html_tv = resp_tv.data.decode('utf-8')
        assert 'Lydd' in html_tv and '/api/telemetry?track=Lydd' in html_tv
        assert 'session=club100_south/cadet_lw/2026-09-12/Lydd/race_1' in html_tv
        assert 'session=club100/cadet/2026-09-12/Lydd/race_2' in html_tv


def test_telemetry_launcher() -> None:
    client = _location_client()

    with patch('auth.get_current_acl', return_value={'see_telemetry': False}):
        assert client.get('/telemetry/').status_code == 403

    resp_get = client.get('/telemetry/')
    assert resp_get.status_code == 200
    assert 'Telemetry Session Viewer' in resp_get.data.decode('utf-8')
    assert client.get('/telemetry').status_code in (200, 308)

    # Single session link, multiple same-meeting links, meeting link, link with query+hash, multi-meeting
    cases = [
        (
            'https://brbrdb.brbrkitten.com/session/club100_south/cadet_lw/2026-09-12/Lydd/15_12_race_13',
            '/telemetry/club100_south/cadet_lw/2026-09-12/Lydd?session_id=15_12_race_13',
        ),
        (
            'https://brbrdb.brbrkitten.com/session/club100_south/cadet_lw/2026-09-12/Lydd/12_14_race_3\n'
            'https://brbrdb.brbrkitten.com/session/club100_south/cadet_lw/2026-09-12/Lydd/15_12_race_13\n',
            '/telemetry/club100_south/cadet_lw/2026-09-12/Lydd?session_id=12_14_race_3,15_12_race_13',
        ),
        (
            'https://brbrdb.brbrkitten.com/telemetry/kartsim/'
            'iame_waterswift_restricted_cadet_uk/2026-10-03/Whilton%20Mill',
            '/telemetry/kartsim/iame_waterswift_restricted_cadet_uk/2026-10-03/Whilton%20Mill',
        ),
        (
            'https://brbrdb.brbrkitten.com/session/club100_south/cadet_lw/2026-09-12/Lydd/race_1\n'
            'https://brbrdb.brbrkitten.com/session/club100/cadet/2026-09-12/Lydd/race_2\n',
            '/telemetry/Lydd?session=club100_south/cadet_lw/2026-09-12/Lydd/race_1'
            '&session=club100/cadet/2026-09-12/Lydd/race_2',
        ),
    ]
    for pasted, expected_loc in cases:
        resp = client.post('/telemetry/', data={'session_links': pasted})
        assert resp.status_code == 302 and resp.headers['Location'] == expected_loc

    # Query params + hash preservation
    resp_qp = client.post(
        '/telemetry/',
        data={
            'session_links': (
                'https://brbrdb.brbrkitten.com/telemetry/kartsim/iame_waterswift_restricted_cadet_uk/'
                '2026-10-03/Whilton%20Mill?session_id=12_30_practice&tab=map#lap-5'
            )
        },
    )
    loc = resp_qp.headers['Location']
    assert resp_qp.status_code == 302
    assert 'session_id=12_30_practice' in loc and 'tab=map' in loc and loc.endswith('#lap-5')

    # Different tracks & invalid text -> 200 error page
    resp_diff = client.post(
        '/telemetry/',
        data={
            'session_links': (
                'https://brbrdb.brbrkitten.com/session/club100_south/cadet_lw/2026-09-12/Lydd/race_1\n'
                'https://brbrdb.brbrkitten.com/session/club100_south/cadet_lw/2026-09-12/Shenington/race_2\n'
            )
        },
    )
    assert resp_diff.status_code == 200 and 'different tracks' in resp_diff.data.decode('utf-8')

    resp_inv = client.post('/telemetry/', data={'session_links': 'just random invalid text'})
    assert resp_inv.status_code == 200 and 'No valid session links found' in resp_inv.data.decode('utf-8')

    # Restricted league in pasted link -> 403
    with patch('auth.get_current_acl', return_value={'see_telemetry': ['rotax']}):
        resp_forb = client.post(
            '/telemetry/',
            data={'session_links': 'https://brbrdb.brbrkitten.com/session/kartsim/cadet/2026-09-12/Lydd/race_1'},
        )
        assert resp_forb.status_code == 403


def test_telemetry_report_views() -> None:
    client = _location_client()

    with patch('location_handlers.report_parser.load_report', return_value=None):
        assert client.get('/telemetry/report/non_existent_report').status_code == 404

    with patch('location_handlers.report_parser.load_report', return_value=({'title': 'Incomplete'}, {}, '<p>x</p>')):
        assert client.get('/telemetry/report/incomplete_report').status_code == 400

    # Single-meeting /telemetry/report/<name> and /telemetry/<meeting>?report=...
    mock_meta = {
        'title': 'Turn 4 Hairpin',
        'league': 'kartsim',
        'class_name': 'cadet',
        'date': '2026-08-21',
        'track': 'Clay Pigeon',
        'session_id': '18_09_practice',
    }
    mock_state = {'tab': 'map', 'sort': 'turn', 'turn': 2, 'lapsA': ['lap-6']}
    mock_body = "<div class='report-test-content'>Hairpin deep dive</div>"
    mock_session = _make_session('18_09_practice')

    with (
        patch('location_handlers.report_parser.load_report', return_value=(mock_meta, mock_state, mock_body)),
        patch('location_handlers.db.find_sessions', return_value=[mock_session]),
        patch('location_handlers.db.load', return_value=pd.DataFrame()),
        patch('location_handlers.db.load_penalties', return_value=pd.DataFrame()),
        patch('location_handlers.db.list_meetings', return_value=[]),
        patch('location_handlers.db.has_telemetry', return_value=False),
        patch('location_handlers.render_template', return_value='RENDERED_REPORT') as mock_render,
    ):
        for url in (
            '/telemetry/report/clay_pigeon_v2_hairpin',
            '/telemetry/kartsim/cadet/2026-08-21/Clay%20Pigeon?report=clay_pigeon_v2_hairpin',
        ):
            mock_render.reset_mock()
            resp = client.get(url)
            assert resp.status_code == 200 and resp.data.decode('utf-8') == 'RENDERED_REPORT'
            kwargs = mock_render.call_args[1]
            assert kwargs['is_report_mode'] is True
            assert kwargs['report_title'] == 'Turn 4 Hairpin'
            assert kwargs['report_html'] == mock_body
            assert kwargs['report_state'] == mock_state

    # Multi-session report + track view with ?report=...
    s1 = _make_session('r1', league='club100', class_name=['cadet'], date='2026-09-12', track_name='Lydd')
    s2 = _make_session('r2', league='club100_south', class_name=['cadet_lw'], date='2026-09-12', track_name='Lydd')
    multi_meta = {'title': 'Turn 3 Mystery Solved', 'date': '2026-09-12', 'track': 'Lydd', 'session_id': 'r1,r2'}

    with (
        patch(
            'location_handlers.report_parser.load_report',
            return_value=(multi_meta, {'xlim': [292.0, 458.0]}, '<p>M</p>'),
        ),
        patch('location_handlers.db.find_sessions', return_value=[s1, s2]),
        patch('location_handlers.render_template', return_value='RENDERED_MULTI') as mock_render,
    ):
        for url in (
            '/telemetry/report/lydd_turn3_mystery_solved',
            '/telemetry/Lydd?report=lydd_turn3_mystery_solved'
            '&session=club100_south/cadet_lw/2026-09-12/Lydd/r1'
            '&session=club100/cadet/2026-09-12/Lydd/r2',
        ):
            mock_render.reset_mock()
            resp = client.get(url)
            assert resp.status_code == 200 and resp.data.decode('utf-8') == 'RENDERED_MULTI'
            kwargs = mock_render.call_args[1]
            assert kwargs['is_report_mode'] is True
            assert kwargs['report_name'] == 'lydd_turn3_mystery_solved'
            assert len(kwargs['telemetry_sessions']) == 2


def test_telemetry_report_content_view() -> None:
    client = _location_client()

    with patch('location_handlers.report_parser.load_report', return_value=None):
        assert client.get('/telemetry/report_content/missing_report').status_code == 404

    mock_meta: dict[str, Any] = {'title': 'Fragment <script>alert(1)</script> Report', 'league': 'kartsim'}
    mock_body = "<div class='test-fragment'>Fragment Body</div>"
    with patch('location_handlers.report_parser.load_report', return_value=(mock_meta, {}, mock_body)):
        with patch('auth.get_current_acl', return_value={'see_telemetry': ['rotax']}):
            assert client.get('/telemetry/report_content/sample_fragment').status_code == 403

        resp = client.get('/telemetry/report_content/sample_fragment')
        assert resp.status_code == 200
        html = resp.data.decode('utf-8')
        assert '<script>alert(1)</script>' not in html
        assert '&lt;script&gt;alert(1)&lt;/script&gt;' in html
        assert '<style>' in html and 'body.report-iframe-body' in html
        assert 'href="/static/css/telemetry_report.css"' not in html
        assert mock_body in html
        for token in (
            'katex.min.css', 'katex.min.js', 'renderMathInElement',
            'window.parent.postMessage', 'data-turn', 'data-open-plot', 'data-tcol',
        ):
            assert token in html
        assert 'data-turn-number' not in html and 'turnNumber' not in html
        for kind in ('turn', 'good', 'brake', 'apex', 'gaze', 'bad'):
            assert f'.telemetry-jump-btn.pill-{kind}' in html
            assert f'.telemetry-jump-btn[data-pill="{kind}"]' in html

    full_body = '<!DOCTYPE html><html><head><title>Full</title></head><body><div>Content</div></body></html>'
    with patch('location_handlers.report_parser.load_report', return_value=(mock_meta, {}, full_body)):
        resp_full = client.get('/telemetry/report_content/sample_full')
        assert resp_full.status_code == 200
        html_full = resp_full.data.decode('utf-8')
        assert 'katex.min.css' in html_full and 'window.parent.postMessage' in html_full
        assert 'data-turn-number' not in html_full and 'turnNumber' not in html_full

    # Multi-session report ACL check in report_content
    multi_meta = {'title': 'Multi', 'sessions': ['club100/cadet/2026-09-12/Lydd/r1']}
    with (
        patch('location_handlers.report_parser.load_report', return_value=(multi_meta, {}, '<p>M</p>')),
        patch('auth.get_current_acl', return_value={'see_telemetry': ['rotax']}),
    ):
        assert client.get('/telemetry/report_content/multi').status_code == 403
