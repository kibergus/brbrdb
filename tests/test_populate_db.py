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


def test_create_schema_photo_tags_table_and_cascade(db_conn: Any) -> None:
    """Verify photo_tags table exists, enforces uniqueness, cascades deletes, and drops cleanly."""
    with db_conn.cursor() as cur:
        cur.execute("""
            INSERT INTO meetings (id, league, meeting_name, meeting_dir, date, track_name)
            VALUES ('club100/2026_05_03_clay', 'club100', 'Clay Round 1',
                    'club100/2026_05_03_clay', '2026-05-03', 'Clay Pigeon')
        """)
        cur.execute("""
            INSERT INTO photos (meeting_id, filename, taken_at, album)
            VALUES ('club100/2026_05_03_clay', 'img1.jpg', '2026-05-03 10:00:00+00', 'Heat 1')
            RETURNING id
        """)
        photo_id = cur.fetchone()[0]

        cur.execute(
            'INSERT INTO photo_tags (photo_id, tag) VALUES (%s, %s) ON CONFLICT DO NOTHING',
            (photo_id, 'overtake'),
        )
        cur.execute(
            'INSERT INTO photo_tags (photo_id, tag) VALUES (%s, %s) ON CONFLICT DO NOTHING',
            (photo_id, 'overtake'),
        )
        cur.execute(
            'INSERT INTO photo_tags (photo_id, tag) VALUES (%s, %s)',
            (photo_id, 'podium'),
        )
        cur.execute('SELECT tag FROM photo_tags WHERE photo_id = %s ORDER BY tag', (photo_id,))
        assert cur.fetchall() == [('overtake',), ('podium',)]

        cur.execute('DELETE FROM photos WHERE id = %s', (photo_id,))
        cur.execute('SELECT COUNT(*) FROM photo_tags WHERE photo_id = %s', (photo_id,))
        assert cur.fetchone()[0] == 0
    db_conn.commit()

    populate_db.create_schema(db_conn, drop_first=True)
    with db_conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.photo_tags')")
        assert cur.fetchone()[0] == 'photo_tags'


def test_racedb_init_skips_ddl_and_ensure_schema_is_idempotent(
    ephemeral_postgres: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RaceDB.__init__ must not run DDL, and ensure_schema() skips DDL once migrated."""
    init_getconn_calls = {'count': 0}
    real_pool_cls = race_db.ThreadedConnectionPool

    class _InitSpyPool:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self._inner = real_pool_cls(*args, **kwargs)

        def getconn(self) -> Any:
            init_getconn_calls['count'] += 1
            return self._inner.getconn()

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    monkeypatch.setattr(race_db, 'ThreadedConnectionPool', _InitSpyPool)
    rdb = race_db.RaceDB(base_dir=str(tmp_path), db_config=ephemeral_postgres)
    assert init_getconn_calls['count'] == 0

    try:
        with rdb.conn.cursor() as cur:
            cur.execute('DROP TABLE IF EXISTS photo_tags CASCADE;')
            cur.execute('ALTER TABLE session_results DROP COLUMN IF EXISTS deleted_lap_times;')
            cur.execute('ALTER TABLE sessions DROP COLUMN IF EXISTS camera_projection;')
        rdb.conn.commit()
        rdb.close()

        rdb.ensure_schema()

        with rdb.conn.cursor() as cur:
            cur.execute("SELECT to_regclass('photo_tags'), to_regclass('idx_photo_tags_tag')")
            reg = cur.fetchone()
            assert reg[0] == 'photo_tags'
            assert reg[1] == 'idx_photo_tags_tag'
            cur.execute('''
                SELECT table_name, column_name
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND (
                    (table_name = 'session_results' AND column_name = 'deleted_lap_times')
                    OR (table_name = 'sessions' AND column_name = 'camera_projection')
                  )
            ''')
            assert set(cur.fetchall()) == {
                ('session_results', 'deleted_lap_times'),
                ('sessions', 'camera_projection'),
            }
        rdb.close()

        # Second ensure_schema() call must execute zero DDL statements
        executed_sql: list[str] = []
        real_pool = rdb._pool

        class _SpyCursor:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def __enter__(self) -> '_SpyCursor':
                self._inner.__enter__()
                return self

            def __exit__(self, *args: Any) -> Any:
                return self._inner.__exit__(*args)

            def execute(self, sql: str, params: Any = None) -> Any:
                executed_sql.append(sql)
                return self._inner.execute(sql, params)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        class _SpyConn:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def cursor(self) -> _SpyCursor:
                return _SpyCursor(self._inner.cursor())

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        class _SpyPool:
            def getconn(self) -> _SpyConn:
                return _SpyConn(real_pool.getconn())

            def putconn(self, conn: _SpyConn) -> None:
                real_pool.putconn(conn._inner)

        rdb._pool = _SpyPool()
        try:
            rdb.ensure_schema()
        finally:
            rdb._pool = real_pool

        ddl_keywords = ('ALTER TABLE', 'CREATE TABLE', 'CREATE INDEX')
        assert not any(kw in sql.upper() for sql in executed_sql for kw in ddl_keywords)
    finally:
        rdb.close()
        rdb._pool.closeall()
