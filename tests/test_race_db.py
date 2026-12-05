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

"""Unit and ephemeral-Postgres integration tests for race_db.py."""

import datetime
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pandas as pd
import pytest

import race_db

TESTDATA_DIR = os.path.join(os.path.dirname(__file__), '..', 'testdata', 'race_db')


def _write_meeting(
    tmp_path: Path,
    meta: dict[str, Any],
    *,
    session_id: str = 's1',
    csv_data: dict[str, list[Any]] | None = None,
    penalties_data: dict[str, list[Any]] | None = None,
    video_data: dict[str, Any] | None = None,
    time_correction: dict[str, float] | None = None,
    extra_meta: dict[str, dict[str, Any]] | None = None,
) -> Path:
    meeting_dir = tmp_path / 'meeting'
    meeting_dir.mkdir(parents=True, exist_ok=True)
    with open(meeting_dir / f'{session_id}_metadata.json', 'w', encoding='utf-8') as f:
        json.dump(meta, f)
    if extra_meta:
        for fname, payload in extra_meta.items():
            with open(meeting_dir / fname, 'w', encoding='utf-8') as f:
                json.dump(payload, f)
    if csv_data is not None:
        pd.DataFrame(csv_data).to_csv(meeting_dir / f'{session_id}.csv', index=False)
    if penalties_data is not None:
        pd.DataFrame(penalties_data).to_csv(meeting_dir / f'{session_id}_penalties.csv', index=False)
    if video_data is not None:
        with open(meeting_dir / 'video.json', 'w', encoding='utf-8') as f:
            json.dump(video_data, f)
    if time_correction is not None:
        with open(meeting_dir / 'time_correction.json', 'w', encoding='utf-8') as f:
            json.dump(time_correction, f)
    return meeting_dir


def test_pure_helpers_and_metadata_properties() -> None:
    assert race_db._to_list(None) == []
    assert race_db._to_list('single') == ['single']
    assert race_db._to_list(['a', 'b']) == ['a', 'b']

    assert race_db._normalize_pos('1.0') == 1
    assert race_db._normalize_pos('DNS') == 'DNS'
    assert race_db._normalize_pos(float('nan')) == 999
    assert race_db._normalize_pos(float('inf')) == 'inf'

    assert race_db._match_class('cadet_lw', ['cadet_lw'], []) is True
    assert race_db._match_class('cadet_lw', ['junior'], []) is False
    assert race_db._match_class('cadet_lw', [], ['Cadet']) is True
    assert race_db._match_class('cadet_lw', [], ['Junior']) is False

    race_db.check_for_dir_traversal([])

    rm = race_db.RaceMetadata(session_start_datetime='2026-05-03 21:18')
    assert (rm.date, rm.time) == ('2026-05-03', '21_18')

    rm_sec = race_db.RaceMetadata(session_start_datetime='2026-05-03 21:18:25')
    assert (rm_sec.date, rm_sec.time) == ('2026-05-03', '21_18')
    assert rm_sec.session_start == datetime.datetime(2026, 5, 3, 21, 18, 25)

    with pytest.raises(ValueError, match='Invalid session_start_datetime format'):
        _ = race_db.RaceMetadata(session_start_datetime='corrupt data').session_start
    with pytest.raises(ValueError, match='Session start time missing'):
        _ = race_db.RaceMetadata(session_start_datetime='').session_start


def test_race_metadata_session_end_errors_and_duration(tmp_path: Path) -> None:
    rm = race_db.RaceMetadata(meeting_dir=str(tmp_path), session_id='s1', session_start_datetime='2026-05-03 10:00')
    with pytest.raises(FileNotFoundError):
        _ = rm.session_end

    pd.DataFrame({'Name': ['A']}).to_csv(tmp_path / 's1.csv', index=False)
    with pytest.raises(ValueError, match='No lap data found'):
        _ = rm.session_end

    pd.DataFrame({'Name': ['A'], 'Lap 1': ['1:00.000'], 'Lap 2': ['30.500']}).to_csv(tmp_path / 's1.csv', index=False)
    assert rm.session_end == datetime.datetime(2026, 5, 3, 10, 1, 30, 500000)


def test_testdata_queries_and_metadata() -> None:
    db = race_db.RaceDB(base_dir=TESTDATA_DIR, db_config={})

    assert 'piston_cup' in db.list_leagues()
    all_meetings = db.list_meetings('piston_cup')
    dates = {m[1] for m in all_meetings}
    assert {'2026-05-10', '2026-05-24'}.issubset(dates)
    assert len(db.list_meetings('piston_cup', year='2026')) > 0
    assert len(db.list_meetings('piston_cup', year='1980')) == 0
    assert db.list_meetings('piston_cup', year='%') == []
    assert '2026' in db.list_years('piston_cup')

    cls = all_meetings[0][0]
    assert len(db.list_meetings('piston_cup', class_name=cls)) > 0
    assert len(db.list_meetings('piston_cup', class_name='nonexistent')) == 0

    drivers = db.get_driver_names()
    assert len(drivers) > 0 and any(name != '' for name in drivers)
    assert len(db.list_meetings('piston_cup', driver_names=drivers[0])) <= len(all_meetings)

    # Session filtering & metadata properties
    sessions = db.find_sessions(leagues='piston_cup')
    assert len(sessions) >= 2 and all(s.league == 'piston_cup' for s in sessions)
    assert any('2026' in s.date for s in sessions)
    assert db.find_sessions(leagues='nonexistent') == []
    assert len(db.find_sessions(leagues='piston_cup', year='2026')) > 0
    assert len(db.find_sessions(leagues='piston_cup', track='Radiator Springs')) > 0
    _ = db.find_sessions(consolidated_classes='Lightweight')

    sid = sessions[0].session_id
    s_by_id = db.find_sessions(session_id=sid)
    assert any(m.session_id == sid for m in s_by_id)

    may_sessions = db.find_sessions(date='2026-05-24', leagues='piston_cup')
    assert len(may_sessions) > 0
    assert len(db.get_session_drivers(may_sessions[0].session_id, may_sessions[0].meeting_folder)) > 0
    start = may_sessions[0].session_start
    end = may_sessions[0].session_end
    assert (start.year, start.month, start.day) == (2026, 5, 24)
    assert 600 < (end - start).total_seconds() < 1200

    # Driver session filter matches actual CSV contents
    driver_sessions = db.find_sessions(driver_names=drivers[0])
    assert len(driver_sessions) > 0
    for ds in driver_sessions:
        csv_df = pd.read_csv(os.path.join(ds.meeting_dir, f'{ds.session_id}.csv'), usecols=['Name'])
        assert drivers[0] in csv_df['Name'].values

    # Full DataFrame & filtered loads
    res = db.load(leagues='piston_cup')
    assert not res.empty and 'piston_cup' in res['League'].values
    for col in ('League', 'LapTimeSeconds', 'SessionName', 'ChampPoints', 'KartNumber'):
        assert col in res.columns
    assert res['Lap'].max() > 0 and res['LapTimeSeconds'].dtype == float

    res_may = db.load(date='2026-05-24')
    assert not res_may.empty and len(res_may['SessionID'].unique()) > 1

    res_driver = db.load(driver_names=drivers[0])
    assert not res_driver.empty and (res_driver['Name'] == drivers[0]).all()
    assert db.load(driver_names='Nonexistent Driver').empty
    assert db.load(date='%').empty


def test_racedb_init_guards_and_telemetry_skip(tmp_path: Path) -> None:
    with pytest.raises(NotADirectoryError, match='Data directory not found'):
        race_db.RaceDB(base_dir=str(tmp_path / 'nonexistent'), db_config={})

    tel_root = tmp_path / 'tel_skip'
    tel_dir = tel_root / 'meeting' / 'telemetry'
    tel_dir.mkdir(parents=True)
    (tel_dir / 'session_metadata.json').write_text(json.dumps({'league': 'test'}), encoding='utf-8')
    db_skip = race_db.RaceDB(base_dir=str(tel_root), db_config={})
    assert db_skip.find_sessions() == []
    with patch('os.path.realpath', side_effect=OSError('Mocked error')):
        assert db_skip._check_path_is_safe('/any/path') is False

    bad_root = tmp_path / 'bad_json'
    (bad_root / 'meeting2').mkdir(parents=True)
    (bad_root / 'meeting2' / 'session_metadata.json').write_text('invalid json', encoding='utf-8')
    with pytest.raises(json.JSONDecodeError):
        race_db.RaceDB(base_dir=str(bad_root), db_config={})

    with patch('glob.glob', return_value=['/etc/passwd_metadata.json']):
        with pytest.raises(ValueError, match='Found metadata file outside base directory'):
            race_db.RaceDB(base_dir=str(tel_root), db_config={})


def test_load_penalties_and_lap_deletion(tmp_path: Path) -> None:
    _write_meeting(
        tmp_path,
        {
            'league': 'test_league',
            'class_name': ['test_class'],
            'track_name': 'test_track',
            'session_name': 'test_session',
            'session_start_datetime': '2026-05-03 10:00',
            'track_conditions': 'Dry',
        },
        csv_data={'Pos': [1, 2], 'Name': ['Driver A', 'Driver B'], 'Lap 1': ['1:00.000', '1:01.000'], 'Lap 2': ['1:00.500', '1:00.800']},  # noqa: E501
        penalties_data={
            'Name': ['Driver A', 'Driver B'],
            'Penalty': ['+5 Seconds Penalty +1 Position', 'Best laptime deleted Excluded'],
        },
        extra_meta={'other_metadata.json': {'league': 'test_league', 'class_name': ['test_class']}},
    )
    db = race_db.RaceDB(base_dir=str(tmp_path), db_config={})

    pens = db.load_penalties(leagues='test_league')
    assert not pens.empty and set(pens['Name']) == {'Driver A', 'Driver B'}
    row_a = pens[pens['Name'] == 'Driver A'].iloc[0]
    row_b = pens[pens['Name'] == 'Driver B'].iloc[0]
    assert row_a['SecondsAdded'] == 5.0 and row_a['PositionsAdded'] == 1.0
    assert row_b['BestLapDeleted'] == 1 and bool(row_b['Excluded']) is True

    df = db.load(leagues='test_league')
    driver_b = df[df['Name'] == 'Driver B']
    assert driver_b['LapTimeDeleted'].any()
    deleted_row = driver_b[driver_b['LapTimeDeleted']].iloc[0]
    assert deleted_row['LapTimeSeconds'] == pytest.approx(60.8)
    assert deleted_row['LapTime'] == '1:00.800'


def test_overlapping_videos_markers_and_time_correction(tmp_path: Path) -> None:
    # Session starts 10:00:00 + 10s time_correction = 10:00:10
    # Lap 1: [10:00:10, 10:01:10], Lap 2: [10:01:10, 10:02:10]
    _write_meeting(
        tmp_path,
        {
            'league': 'test_league',
            'class_name': ['test_class'],
            'track_name': 'test_track',
            'session_name': 'test_session',
            'session_start_datetime': '2026-05-03 10:00',
            'session_id': 's1',
        },
        csv_data={'Pos': [1], 'Name': ['Driver A'], 'Lap 1': ['1:00.000'], 'Lap 2': ['1:00.000']},
        time_correction={'s1': 10.0},
        video_data={
            '_comment': {'ignored': True},
            'video_within.mp4': {'start': '2026-05-03T10:00:10+01:00', 'end': '2026-05-03T10:00:20+01:00'},
            'video_crossing.mp4': {'start': '2026-05-03T10:00:50+01:00', 'end': '2026-05-03T10:01:20+01:00'},
        },
    )
    db = race_db.RaceDB(base_dir=str(tmp_path), db_config={})
    sessions = db.find_sessions(leagues='test_league')
    df = db.load(leagues='test_league')

    videos = db.get_overlapping_videos(sessions[0], df)
    by_name = {v['filename']: v for v in videos}
    assert set(by_name.keys()) == {'video_within.mp4', 'video_crossing.mp4'}

    assert by_name['video_within.mp4']['markers'] == [
        {'driver': 'Driver A', 'lap': 1, 'video_time': 0.0, 'lap_time': 60.0}
    ]
    cross_markers = sorted(by_name['video_crossing.mp4']['markers'], key=lambda m: m['lap'])
    assert [(m['lap'], m['video_time']) for m in cross_markers] == [(1, 0.0), (2, 20.0)]
    assert db.get_overlapping_videos(sessions[0], pd.DataFrame()) == []

    # Naive video timestamps + corrupt time_correction.json must not crash
    (tmp_path / 'meeting' / 'time_correction.json').write_text('{bad', encoding='utf-8')
    (tmp_path / 'meeting' / 'video.json').write_text(
        json.dumps({'naive.mp4': {'start': '2026-05-03T10:00:10', 'end': '2026-05-03T10:00:20'}}),
        encoding='utf-8',
    )
    naive_videos = db.get_overlapping_videos(sessions[0], df)
    assert len(naive_videos) == 1 and naive_videos[0]['filename'] == 'naive.mp4'


def test_multi_class_and_condition_filtering(tmp_path: Path) -> None:
    _write_meeting(
        tmp_path,
        {
            'league': 'test_league',
            'class_name': ['class_a', 'class_b'],
            'track_name': 'test_track',
            'session_name': 'test_session',
            'session_start_datetime': '2026-05-02 11:00',
            'short_name': 'Practice 1',
            'track_conditions': 'Wet',
        },
        csv_data={'Pos': [1, 2], 'Name': ['Driver A', 'Driver B'], 'Lap 1': ['1:00.000', '1:01.000']},
    )
    db = race_db.RaceDB(base_dir=str(tmp_path), db_config={})

    df_a = db.load(classes='class_a')
    assert not df_a.empty and (df_a['Class'] == 'class_a').all()
    df_b = db.load(classes='class_b')
    assert not df_b.empty and (df_b['Class'] == 'class_b').all()

    df_both = db.load(classes=('class_a', 'class_b'))
    assert len(df_both) == 2 and (df_both['Class'] == 'class_a').all()
    df_none = db.load()
    assert len(df_none) == 2 and (df_none['Class'] == 'class_a').all()

    sessions = db.find_sessions(classes=('class_a', 'class_b'))
    assert len(sessions) == 1 and set(sessions[0].class_name) == {'class_a', 'class_b'}
    assert len(db.find_sessions(classes='class_c')) == 0
    assert len(db.find_sessions(track_conditions='Wet')) == 1
    assert len(db.find_sessions(track_conditions='Dry')) == 0


def test_race_db_track_mappings_and_championship(tmp_path: Path) -> None:
    tracks_dir = tmp_path / 'tracks'
    tracks_dir.mkdir()
    (tracks_dir / 'rowrah_lakeland_circuit_2026.json').write_text(
        json.dumps({'track_name': 'Rowrah Lakeland Circuit 2026', 'aliases': ['Rowrah', 'Rowrah Lakeland']}),
        encoding='utf-8',
    )
    (tracks_dir / 'buckmore_park_2026.json').write_text(
        json.dumps({'track_name': 'Buckmore Park', 'aliases': []}),
        encoding='utf-8',
    )
    geojson_data = {'type': 'FeatureCollection', 'features': []}
    (tracks_dir / 'buckmore_park_2026.geojson').write_text(json.dumps(geojson_data), encoding='utf-8')
    (tracks_dir / 'corrupt.json').write_text('{bad json', encoding='utf-8')

    champ_dir = tmp_path / 'fat_pro' / 'cadet'
    champ_dir.mkdir(parents=True)
    (champ_dir / 'championship_2026.json').write_text(json.dumps({'standings': []}), encoding='utf-8')
    (champ_dir / 'championship_2025.json').write_text('{bad json', encoding='utf-8')

    db = race_db.RaceDB(base_dir=str(tmp_path), db_config={})

    mappings = db.get_track_mappings()
    assert mappings['rowrah'] == 'rowrah_lakeland_circuit_2026'
    assert mappings['rowrah lakeland'] == 'rowrah_lakeland_circuit_2026'
    assert mappings['buckmore park'] == 'buckmore_park_2026'

    t1 = db.get_track('Rowrah')
    assert t1 is not None and t1['track_name'] == 'Rowrah Lakeland Circuit 2026' and 'geojson' not in t1
    t1_full = db.get_track('Rowrah Lakeland Circuit 2026')
    assert t1_full is not None and t1_full['track_name'] == 'Rowrah Lakeland Circuit 2026'

    t2 = db.get_track('Buckmore Park')
    assert t2 is not None and t2['track_name'] == 'Buckmore Park' and t2['geojson'] == geojson_data
    assert db.get_track('Non-existent Track') is None

    assert db.get_championship('fat_pro', 'cadet', '2026') == {'standings': []}
    assert db.get_championship('fat_pro', 'cadet', '2025') is None
    assert db.get_championship('fat_pro', 'cadet', '2024') is None


def test_has_telemetry_helper(tmp_path: Path) -> None:
    db = race_db.RaceDB(base_dir=str(tmp_path), db_config={})
    meeting_dir = tmp_path / 'meeting'
    telemetry_dir = meeting_dir / 'telemetry'
    telemetry_dir.mkdir(parents=True)

    assert not db.has_telemetry(str(meeting_dir))

    # Aux-only .active/ does not count as primary telemetry
    aux_sub = telemetry_dir / '12_00_driver.active' / 'aux_spikerbit'
    aux_sub.mkdir(parents=True)
    (aux_sub / 'seg.brt1').write_bytes(b'x')
    assert not db.has_telemetry(str(meeting_dir))

    # Primary .active/_primary counts
    prim_sub = telemetry_dir / '12_00_driver.active' / '_primary'
    prim_sub.mkdir(parents=True)
    (prim_sub / 'seg.brt1').write_bytes(b'x')
    assert db.has_telemetry(str(meeting_dir), '12_00') is True

    # Legacy CSV and .primary.brtc prefix matching
    (telemetry_dir / '10_00_session_driver.csv').write_text('data', encoding='utf-8')
    (telemetry_dir / '14_00_session_driver.primary.brtc').write_bytes(b'BRTC')
    assert db.has_telemetry(str(meeting_dir), '10_00_session') is True
    assert db.has_telemetry(str(meeting_dir), '14_00_session') is True
    assert db.has_telemetry(str(meeting_dir), '11_00_session') is False
