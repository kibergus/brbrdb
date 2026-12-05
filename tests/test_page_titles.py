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

"""Integration checks verifying rendered <title> tags across all page routes."""

from collections.abc import Iterator
import os
import re
from typing import Any

from flask.testing import FlaskClient
import psycopg2
import pytest

import app
import database
import gallery_handlers
import race_db
from utils import populate_db


@pytest.fixture(scope='module')
def test_client_with_db(ephemeral_postgres: dict[str, Any]) -> Iterator[FlaskClient]:
    try:
        database.db.close()
    except Exception:
        pass

    testdata_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'testdata', 'race_db'))

    conn = psycopg2.connect(**ephemeral_postgres)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("""
            SELECT pg_terminate_backend(pid)
            FROM pg_stat_activity
            WHERE datname = current_database() AND pid <> pg_backend_pid();
        """)
    conn.close()

    conn = psycopg2.connect(**ephemeral_postgres)
    populate_db.create_schema(conn, drop_first=True)
    populate_db.populate_database(testdata_dir, conn)
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO photos (meeting_id, filename, taken_at, album)
            VALUES ('bar/2026_05_24_radiator_springs', 'photo1.jpg', '2026-05-24 10:00:00+00', 'album1')
            ON CONFLICT DO NOTHING
        """)
        cur.execute("""
            INSERT INTO videos (meeting_id, filename, start_time, end_time)
            VALUES ('bar/2026_05_24_radiator_springs', 'video1.mp4', '2026-05-24 10:00:00+00', '2026-05-24 10:10:00+00')
            ON CONFLICT DO NOTHING
        """)
    conn.commit()
    conn.close()

    new_db = race_db.RaceDB(base_dir=testdata_dir, db_config=ephemeral_postgres)
    database.db = new_db
    app.db = new_db
    gallery_handlers.db = new_db

    with app.app.test_client() as client:
        yield client


def _extract_title(response_data: bytes) -> str:
    html = response_data.decode('utf-8')
    match = re.search(r'<title>(.*?)</title>', html, re.DOTALL)
    return match.group(1).strip() if match else ''


def test_core_page_titles(test_client_with_db: FlaskClient) -> None:
    expected_titles = (
        ('/league', 'BrBrDb'),
        ('/about', 'About BrBrDb'),
        ('/settings', 'Settings - BrBrDb'),
        ('/auth', 'Authentication - BrBrDb'),
        ('/auth_builder', 'Auth Builder - BrBrDb'),
        ('/drivers', 'BrBrPeople'),
        ('/driver/Driver%201', 'BrBrPeople: Driver 1'),
        ('/league/piston_cup', 'Piston Cup - BrBrDb'),
        ('/league/piston_cup/pro', 'Piston Cup pro - BrBrDb'),
        ('/meeting/piston_cup/pro/2026-05-24/Radiator%20Springs', '2026-05-24 - Radiator Springs - BrBrDb'),
    )
    for url, title in expected_titles:
        resp = test_client_with_db.get(url)
        assert resp.status_code == 200
        assert _extract_title(resp.data) == title


def test_gallery_page_titles(test_client_with_db: FlaskClient) -> None:
    expected_titles = (
        ('/gallery', 'BrBrGallery'),
        ('/gallery?league=piston_cup', 'BrBrGallery: Piston Cup'),
        ('/gallery?league=piston_cup&meeting=2026-05-24', 'BrBrGallery: 2026-05-24 - Radiator Springs'),
        (
            '/gallery?league=piston_cup&meeting=2026-05-24&photo=photo1.jpg',
            'BrBrGallery: photo1.jpg - 2026-05-24 - Radiator Springs',
        ),
        (
            '/gallery?league=piston_cup&meeting=2026-05-24&video=video1.mp4',
            'BrBrGallery: video1.mp4 - 2026-05-24 - Radiator Springs',
        ),
    )
    for url, title in expected_titles:
        resp = test_client_with_db.get(url)
        assert resp.status_code == 200
        assert _extract_title(resp.data) == title
