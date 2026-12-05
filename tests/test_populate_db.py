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

"""Unit and ephemeral-Postgres integration tests for utils/populate_db.py."""

from collections.abc import Iterator
import json
import os
from pathlib import Path
from typing import Any

import pandas as pd
import psycopg2
import pytest

import race_db
from utils import populate_db


@pytest.fixture
def db_conn(ephemeral_postgres: dict[str, Any]) -> Iterator[Any]:
    """Provide a fresh database connection with a clean schema for each test."""
    conn = psycopg2.connect(**ephemeral_postgres)
    populate_db.create_schema(conn, drop_first=True)
    yield conn
    conn.close()


def _write_session(
    root: Path,
    rel_dir: str,
    meta: dict[str, Any],
    csv_data: dict[str, list[Any]],
    *,
    session_id: str = 's1',
    penalties_data: dict[str, list[Any]] | None = None,
) -> Path:
    meeting_dir = root / rel_dir
    meeting_dir.mkdir(parents=True, exist_ok=True)
    meta_path = meeting_dir / f'{session_id}_metadata.json'
    meta_path.write_text(json.dumps(meta), encoding='utf-8')
    pd.DataFrame(csv_data).to_csv(meeting_dir / f'{session_id}.csv', index=False)
    if penalties_data is not None:
        pd.DataFrame(penalties_data).to_csv(meeting_dir / f'{session_id}_penalties.csv', index=False)
    return meta_path


def test_populate_database_basic(db_conn: Any, tmp_path: Path) -> None:
    """Test populating the database from files and basic schema correctness."""
    _write_session(
        tmp_path,
        'league_a/2026_05_03_clay_pigeon',
        {
            'league': 'club100',
            'class_name': ['Senior'],
            'track_name': 'Clay Pigeon',
            'session_name': 'Senior Heat 1',
            'short_name': 'Heat 1',
            'meeting_name': 'Clay Pigeon Round 1',
            'session_start_datetime': '2026-05-03 10:00',
            'track_conditions': 'Dry',
            'temperature': '18.5',
            'weather': 'Sunny',
            'alphatiming_url': 'http://example.com',
        },
        {
            'Pos': [1, 2],
            'Name': ['Driver A', 'Driver B'],
            'No': ['10', '34E'],
            'Positions Gained': [0, 2],
            'Gap': ['', '+1.200s'],
            'ChampPoints': [50, 48],
            'Lap 0': ['0.000', '0.000'],
            'Lap 1': ['1:00.500', '1:01.000'],
            'Lap 2': ['1:00.200', '1:00.800'],
        },
    )
    populate_db.populate_database(str(tmp_path), db_conn, clean_orphans=True)

    with db_conn.cursor() as cur:
        cur.execute('SELECT league, id, track_name FROM meetings')
        assert cur.fetchone() == ('club100', 'league_a/2026_05_03_clay_pigeon', 'Clay Pigeon')

        cur.execute('SELECT driver_name FROM drivers ORDER BY driver_name')
        assert cur.fetchall() == [('Driver A',), ('Driver B',)]

        cur.execute('SELECT session_id, class_name, temperature FROM sessions')
        assert cur.fetchone() == ('2026_05_03_clay_pigeon_s1', ['Senior'], 18.5)

        cur.execute('''
            SELECT d.driver_name, r.pos, r.positions_gained, r.champ_points,
                   r.best_lap_seconds, r.lap_times, r.kart_number
            FROM session_results r
            JOIN drivers d ON r.driver_id = d.id
            ORDER BY d.driver_name
        ''')
        results = cur.fetchall()
        assert results[0][:4] == ('Driver A', '1', 0, 50)
        assert results[0][4] == pytest.approx(60.200)
        assert results[0][5:] == ([0.0, 60.5, 60.2], '10')
        assert results[1][:4] == ('Driver B', '2', 2, 48)
        assert results[1][4] == pytest.approx(60.800)
        assert results[1][5:] == ([0.0, 61.0, 60.8], '34E')


def test_populate_database_penalties(db_conn: Any, tmp_path: Path) -> None:
    """Test parsing penalties and applying lap time deletions to session_results."""
    _write_session(
        tmp_path,
        'club100/2026_05_03_clay_pigeon',
        {
            'league': 'club100',
            'class_name': ['Senior'],
            'track_name': 'Clay Pigeon',
            'session_name': 'Senior Heat 1',
            'session_start_datetime': '2026-05-03 10:00',
        },
        {
            'Pos': [1, 2],
            'Name': ['Driver A', 'Driver B'],
            'Lap 1': ['1:00.000', '1:01.000'],
            'Lap 2': ['1:00.500', '1:00.800'],
        },
        penalties_data={
            'Name': ['Driver A', '  Driver B  '],
            'Penalty': ['+5 Seconds Penalty', 'Best laptime deleted'],
        },
    )
    populate_db.populate_database(str(tmp_path), db_conn, clean_orphans=True)

    with db_conn.cursor() as cur:
        cur.execute('''
            SELECT d.driver_name, p.penalty_desc, p.seconds_added, p.best_lap_deleted
            FROM penalties p
            JOIN drivers d ON p.driver_id = d.id
            ORDER BY d.driver_name
        ''')
        assert cur.fetchall() == [
            ('Driver A', '+5 Seconds Penalty', 5.0, False),
            ('Driver B', 'Best laptime deleted', 0.0, True),
        ]

        cur.execute('''
            SELECT d.driver_name, r.best_lap_seconds, r.lap_times, r.deleted_lap_times
            FROM session_results r
            JOIN drivers d ON r.driver_id = d.id
            ORDER BY d.driver_name
        ''')
        results = cur.fetchall()
        assert results[0][0] == 'Driver A' and results[0][1] == pytest.approx(60.0)
        assert results[0][2:] == ([None, 60.0, 60.5], [None, None, None])
        assert results[1][0] == 'Driver B' and results[1][1] == pytest.approx(61.0)
        assert results[1][2] == [None, 61.0, None]
        assert results[1][3] == [None, None, pytest.approx(60.8)]


def test_populate_database_sync_and_orphans(db_conn: Any, tmp_path: Path) -> None:
    """Test that populate_database purges meetings, sessions, and drivers removed from disk."""
    _write_session(
        tmp_path,
        'club100/2026_05_03_clay_pigeon',
        {'league': 'club100', 'class_name': ['Senior'], 'track_name': 'Clay Pigeon', 'session_name': 'Clay Heat 1', 'session_start_datetime': '2026-05-03 10:00'},  # noqa: E501
        {'Pos': [1], 'Name': ['Driver A'], 'Lap 1': ['1:00.0']},
    )
    m2_meta = _write_session(
        tmp_path,
        'club100/2026_05_10_buckmore_park',
        {'league': 'club100', 'class_name': ['Senior'], 'track_name': 'Buckmore Park', 'session_name': 'Buckmore Heat 1', 'session_start_datetime': '2026-05-10 11:00'},  # noqa: E501
        {'Pos': [1], 'Name': ['Driver B'], 'Lap 1': ['1:01.0']},
        session_id='s2',
    )

    populate_db.populate_database(str(tmp_path), db_conn, clean_orphans=True)
    with db_conn.cursor() as cur:
        cur.execute('SELECT (SELECT COUNT(*) FROM meetings), (SELECT COUNT(*) FROM sessions), (SELECT COUNT(*) FROM drivers)')  # noqa: E501
        assert cur.fetchone() == (2, 2, 2)

    os.remove(m2_meta)
    populate_db.populate_database(str(tmp_path), db_conn, clean_orphans=True)

    with db_conn.cursor() as cur:
        cur.execute('SELECT id FROM meetings')
        assert cur.fetchall() == [('club100/2026_05_03_clay_pigeon',)]
        cur.execute('SELECT session_id FROM sessions')
        assert cur.fetchall() == [('2026_05_03_clay_pigeon_s1',)]
        cur.execute('SELECT driver_name FROM drivers')
        assert cur.fetchall() == [('Driver A',)]

    # Verify failed session rolls back cleanly without aborting subsequent orphans sync
    _write_session(
        tmp_path,
        'club100/2026_05_17_bad',
        {'league': 'club100', 'class_name': ['Senior'], 'track_name': 'Clay Pigeon', 'session_name': 'Bad Heat', 'session_start_datetime': '2026-05-17 09:00'},  # noqa: E501
        {'Pos': [1], 'Name': ['Driver C'], 'Lap 1': ['1:02.0']},
        session_id='s_bad',
    )
    orig_populate = populate_db.populate_single_session

    def flaky_populate(meta_path: str, conn: Any, base_dir: str) -> str:
        if '2026_05_17_bad' in meta_path:
            with conn.cursor() as c:
                c.execute('SELECT * FROM nonexistent_table_to_abort_tx')
        return orig_populate(meta_path, conn, base_dir)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(populate_db, 'populate_single_session', flaky_populate)
        populate_db.populate_database(str(tmp_path), db_conn, clean_orphans=True)

    with db_conn.cursor() as cur:
        cur.execute('SELECT session_id FROM sessions')
        assert cur.fetchall() == [('2026_05_03_clay_pigeon_s1',)]


def test_populate_database_duplicate_driver(db_conn: Any, tmp_path: Path) -> None:
    """Test duplicate driver entries (e.g. valid + DNS) keep the first result without UniqueViolation."""
    _write_session(
        tmp_path,
        'club100/2026_05_03_clay_pigeon',
        {'league': 'club100', 'class_name': ['Senior'], 'track_name': 'Clay Pigeon', 'session_name': 'Senior Heat 1', 'session_start_datetime': '2026-05-03 10:00'},  # noqa: E501
        {'Pos': ['1', 'DNS'], 'Name': ['Driver A', 'Driver A'], 'Lap 1': ['1:00.000', ''], 'Lap 2': ['1:00.500', '']},
    )
    populate_db.populate_database(str(tmp_path), db_conn, clean_orphans=True)

    with db_conn.cursor() as cur:
        cur.execute('''
            SELECT d.driver_name, r.pos, r.best_lap_seconds
            FROM session_results r
            JOIN drivers d ON r.driver_id = d.id
        ''')
        rows = cur.fetchall()
        assert len(rows) == 1 and rows[0][:2] == ('Driver A', '1')
        assert rows[0][2] == pytest.approx(60.0)


def test_populate_db_pure_helpers(tmp_path: Path) -> None:
    for raw, expected in (
        ('10', '10'), (10, '10'), (10.0, '10'), ('10.0', '10'),
        ('34E', '34E'), ('N12', 'N12'), ('14A', '14A'), ('0', '0'), (0, '0'),
        (None, None), (float('nan'), None), ('', None), ('   ', None), ('NaN', None), ('nan', None),
    ):
        assert populate_db.normalize_kart_number(raw) == expected

    assert populate_db.parse_temperature(None) is None
    assert populate_db.parse_temperature('18.5') == pytest.approx(18.5)
    assert populate_db.parse_temperature('Track 21.4 C') == pytest.approx(21.4)
    assert populate_db.parse_temperature('dry') is None

    assert populate_db.parse_champ_points(pd.Series({'ChampPoints': 25.0})) == 25
    assert populate_db.parse_champ_points(pd.Series({'CPts': '18'})) == 18
    assert populate_db.parse_champ_points(pd.Series({'Points': 'bad'})) is None
    assert populate_db._normalize_pos(float('inf')) == 'inf'
    assert populate_db._normalize_pos('-inf') == '-inf'

    outside = tmp_path / 'outside.json'
    outside.write_text('{}', encoding='utf-8')
    base = tmp_path / 'db'
    base.mkdir()
    assert populate_db._check_path_is_safe(str(base), str(base / 'ok.json')) is True
    assert populate_db._check_path_is_safe(str(base), str(outside)) is False

    pen_csv = tmp_path / 'pens.csv'
    pd.DataFrame({'Name': ['A'], 'Penalty': ['Excluded +2 Positions +3.5 Seconds']}).to_csv(pen_csv, index=False)
    pen_df = populate_db._load_penalty_file(str(pen_csv))
    assert pen_df.iloc[0]['PositionsAdded'] == 2.0
    assert pen_df.iloc[0]['SecondsAdded'] == 3.5
    assert bool(pen_df.iloc[0]['Excluded']) is True


def test_populate_single_session_and_racedb_camera_projection(tmp_path: Path) -> None:
    """Verify camera_projection JSONB persists in Postgres and survives partial metadata re-ingest."""
    meta = {
        'league': 'rfactor2',
        'class_name': ['rotax_senior_max'],
        'track_name': 'Buckmore Park',
        'session_name': 'Practice',
        'short_name': 'Practice',
        'session_start_datetime': '2026-11-15 12:30:00',
        'camera_projection': {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]},
    }
    meta_path = _write_session(
        tmp_path,
        'rfactor2/rotax_senior_max/2026_11_15_buckmore_park',
        meta,
        {'Pos': ['1'], 'Name': ['Driver A'], 'Lap 1': ['55.000']},
        session_id='12_30_practice',
    )

    rdb = race_db.RaceDB(base_dir=str(tmp_path), db_config={})
    try:
        sid = '2026_11_15_buckmore_park_12_30_practice'
        with rdb.conn.cursor() as cur:
            cur.execute('SELECT camera_projection FROM sessions WHERE session_id = %s', (sid,))
            assert cur.fetchone() == ({'vfov_deg': 50.0, 'resolution_px': [1920, 1080]},)

        sessions = rdb.find_sessions(leagues='rfactor2', track='Buckmore Park')
        assert len(sessions) == 1 and sessions[0].camera_projection == {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}

        # Re-ingest omitting camera_projection -> retains DB value
        meta_path.write_text(json.dumps({k: v for k, v in meta.items() if k != 'camera_projection'}), encoding='utf-8')
        populate_db.populate_single_session(str(meta_path), rdb.conn, str(tmp_path))
        rdb.conn.commit()

        sessions_after = rdb.find_sessions(leagues='rfactor2', track='Buckmore Park')
        assert len(sessions_after) == 1
        assert sessions_after[0].camera_projection == {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}
    finally:
        rdb.close()
