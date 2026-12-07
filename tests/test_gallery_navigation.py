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

"""Integration and unit tests for gallery navigation, media serving, and helpers."""

from collections.abc import Iterator
import io
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

from PIL import Image as PILImage
import psycopg2
import pytest

import app
import database
import gallery_handlers
from gallery_handlers import _sort_albums_chronologically
import race_db
from race_db import RaceMetadata

REMOTE_ENV: dict[str, str] = {'REMOTE_ADDR': '192.168.1.100'}
LOCAL_ENV: dict[str, str] = {'REMOTE_ADDR': '127.0.0.1'}


@pytest.fixture
def populated_db_conn(ephemeral_postgres: dict[str, Any]) -> Iterator[None]:
    try:
        database.db.close()
    except Exception:
        pass

    testdata_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'testdata', 'race_db'))
    new_db = race_db.RaceDB(base_dir=testdata_dir, db_config=ephemeral_postgres)
    database.db = new_db
    app.db = new_db
    gallery_handlers.db = new_db

    conn = psycopg2.connect(**ephemeral_postgres)
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO photos (meeting_id, filename, taken_at, album)
            VALUES ('bar/2026_05_24_radiator_springs', 'photo1.jpg', '2026-05-24 10:00:00+00', 'album1')
        """)
        cur.execute("""
            INSERT INTO videos (meeting_id, filename, start_time, end_time)
            VALUES ('bar/2026_05_24_radiator_springs', 'video1.mp4', '2026-05-24 10:00:00+00', '2026-05-24 10:10:00+00')
        """)
        cur.execute("""
            INSERT INTO meetings (id, league, meeting_name, meeting_dir, date, track_name)
            VALUES ('mock_rotax_meeting', 'rotax', 'Rotax Meeting 1', 'mock_rotax_meeting', '2026-03-15', 'Llandow')
        """)
        cur.execute("""
            INSERT INTO photos (meeting_id, filename, taken_at, album)
            VALUES ('mock_rotax_meeting', 'photo2.jpg', '2026-03-15 11:00:00+00', 'album2')
        """)
        cur.execute("""
            INSERT INTO meetings (id, league, meeting_name, meeting_dir, date, track_name)
            VALUES (
                'mock_kartsim_meeting', 'kartsim', 'KartSim Meeting 1',
                'mock_kartsim_meeting', '2026-04-20', 'Virtual'
            )
        """)
        cur.execute("""
            INSERT INTO photos (meeting_id, filename, taken_at, album)
            VALUES ('mock_kartsim_meeting', 'photo3.jpg', '2026-04-20 12:00:00+00', 'album3')
        """)
    conn.commit()
    conn.close()
    yield


def test_gallery_root_and_league_views(populated_db_conn: Any) -> None:
    client = app.app.test_client()
    mock_keys = {
        'with_gal': {'see_gallery': True},
        'no_gal': {'see_gallery': False},
    }
    with patch('auth.load_keys', return_value=mock_keys):
        client.set_cookie('auth_key', 'with_gal')
        resp_root = client.get('/gallery', environ_base=REMOTE_ENV)
        assert resp_root.status_code == 200
        html_root = resp_root.get_data(as_text=True)
        for league_id in ('piston_cup', 'rotax', 'kartsim'):
            assert f'/gallery?league={league_id}' in html_root

        resp_league = client.get('/gallery?league=piston_cup', environ_base=REMOTE_ENV)
        assert resp_league.status_code == 200
        html_league = resp_league.get_data(as_text=True)
        assert 'Radiator Springs' in html_league
        assert (
            '/gallery?league=piston_cup&amp;meeting=2026-05-24' in html_league
            or '/gallery?league=piston_cup&meeting=2026-05-24' in html_league
        )

        assert client.get('/gallery?league=invalid_league', environ_base=REMOTE_ENV).status_code == 404

        client.set_cookie('auth_key', 'no_gal')
        assert client.get('/gallery', environ_base=REMOTE_ENV).status_code == 403
        assert client.get('/gallery?league=kartsim', environ_base=REMOTE_ENV).status_code == 403


def test_gallery_meeting_navigation_and_direct_media_urls(populated_db_conn: Any) -> None:
    client = app.app.test_client()
    mock_keys = {'test_key': {'see_gallery': True, 'see_leagues': ['*']}}
    with patch('auth.load_keys', return_value=mock_keys):
        client.set_cookie('auth_key', 'test_key')

        # Meeting breadcrumbs + video data-url
        resp = client.get('/gallery?league=piston_cup&meeting=2026-05-24', environ_base=REMOTE_ENV)
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        for token in (
            '/gallery', 'league=piston_cup', 'Meeting', '/meeting/piston_cup/',
            'data-url="/video_file/piston_cup/2026_05_24_radiator_springs/video1.mp4"',
        ):
            assert token in html

        # Direct ?photo=... URL
        resp_photo = client.get(
            '/gallery?league=piston_cup&meeting=2026-05-24&photo=photo1.jpg',
            environ_base=REMOTE_ENV,
        )
        assert resp_photo.status_code == 200
        html_photo = resp_photo.get_data(as_text=True)
        assert 'data-filename="photo1.jpg"' in html_photo and 'initMediaFromUrl' in html_photo
        assert '<title>BrBrGallery: photo1.jpg - 2026-05-24 - Radiator Springs</title>' in html_photo

        # Direct ?video=... URL (exact filename and relative album/path resolving to basename)
        for video_arg in ('video1.mp4', 'SomeAlbum%2Fvideo1.mp4'):
            resp_video = client.get(
                f'/gallery?league=piston_cup&meeting=2026-05-24&video={video_arg}',
                environ_base=REMOTE_ENV,
            )
            assert resp_video.status_code == 200
            html_video = resp_video.get_data(as_text=True)
            assert 'data-filename="video1.mp4"' in html_video
            assert '<title>BrBrGallery: video1.mp4 - 2026-05-24 - Radiator Springs</title>' in html_video

        # Wrong album query param still resolves to photo1.jpg's actual album
        resp_wrong_alb = client.get(
            '/gallery?league=piston_cup&meeting=2026-05-24&album=nonexistent_album&photo=photo1.jpg',
            environ_base=REMOTE_ENV,
        )
        assert resp_wrong_alb.status_code == 200
        assert 'data-filename="photo1.jpg"' in resp_wrong_alb.get_data(as_text=True)

        # Invalid meeting date returns 400 (instead of Postgres 500) and helper returns False
        assert client.get('/gallery?league=piston_cup&meeting=not-a-date', environ_base=REMOTE_ENV).status_code == 400
        assert gallery_handlers.has_meeting_gallery('piston_cup', 'not-a-date') is False


def test_gallery_hamburger_menu_session_link(populated_db_conn: Any) -> None:
    client = app.app.test_client()
    mock_keys = {'test_key': {'see_gallery': True, 'see_leagues': ['*']}}
    mock_session = RaceMetadata(
        league='piston_cup',
        class_name=['cadet'],
        track_name='Radiator Springs',
        session_name='Cadet Heat 1',
        meeting_name='Radiator Springs',
        meeting_dir='bar/2026_05_24_radiator_springs',
        meeting_folder='2026_05_24_radiator_springs',
        session_id='session_123',
        session_start_datetime='2026-05-24 10:20:00',
    )
    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('database.db.find_sessions', return_value=[mock_session]),
    ):
        client.set_cookie('auth_key', 'test_key')

        resp = client.get('/gallery?league=piston_cup&meeting=2026-05-24', environ_base=REMOTE_ENV)
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert '/meeting/piston_cup/' in html and 'Meeting results' in html
        assert 'Session results' not in html and 'nav-dropdown-divider' in html

        resp_album = client.get(
            '/gallery?league=piston_cup&meeting=2026-05-24&album=Cadet+Heat+1',
            environ_base=REMOTE_ENV,
        )
        assert resp_album.status_code == 200
        html_album = resp_album.get_data(as_text=True)
        assert '/meeting/piston_cup/' in html_album and 'Meeting results' in html_album
        assert '/session/piston_cup/' in html_album and 'Session results' in html_album
        assert 'nav-dropdown-divider' in html_album


def test_context_aware_gallery_link_and_helpers(populated_db_conn: Any) -> None:
    client = app.app.test_client()
    mock_keys = {'test_key': {'see_gallery': True, 'see_leagues': ['*']}}
    with patch('auth.load_keys', return_value=mock_keys):
        client.set_cookie('auth_key', 'test_key')
        response = client.get('/meeting/rotax/cadet/2026-03-15/Llandow', environ_base=REMOTE_ENV)
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert (
            'href="/gallery?league=rotax&amp;meeting=2026-03-15"' in html
            or 'href="/gallery?league=rotax&meeting=2026-03-15"' in html
        )

    with (
        patch('auth.load_keys', return_value=mock_keys),
        app.app.test_request_context('/', headers={'X-API-Key': 'test_key'}, environ_base=REMOTE_ENV),
    ):
        assert gallery_handlers.has_meeting_gallery('rotax', '2026-03-15') is True
        assert gallery_handlers.has_meeting_gallery('rotax', '1999-01-01') is False
        assert gallery_handlers.has_league_gallery('rotax') is True
        assert gallery_handlers.has_league_gallery('nonexistent') is False


def test_gallery_helpers_and_about_page() -> None:
    client = app.app.test_client()
    response = client.get('/about', environ_base=LOCAL_ENV)
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    for token in ('Why', 'Terms of use', 'Privacy', 'Gallery'):
        assert token in html

    sessions = [
        RaceMetadata(league='club100', session_name='Cadet Heat 1', session_id='s1', session_start_datetime='2026-02-21 10:00'),  # noqa: E501
        RaceMetadata(league='club100', session_name='Cadet Heat 2', session_id='s2', session_start_datetime='2026-02-21 11:30'),  # noqa: E501
    ]
    assert _sort_albums_chronologically({'Podium', 'Cadet Heat 2', 'Cadet Heat 1', 'Paddock'}, sessions) == [
        'Cadet Heat 1', 'Cadet Heat 2', 'Paddock', 'Podium',
    ]
    assert gallery_handlers._clean_session_name('Race 1: Cadet / Final') == 'Cadet Final'
    assert gallery_handlers._determine_video_album('AlbumA/clip.mp4', []) == 'AlbumA'
    assert gallery_handlers._determine_video_album('clip.mp4', sessions[:1]) == 'Cadet Heat 1'
    assert gallery_handlers._determine_video_album('clip.mp4', []) == 'saturday'


def test_media_file_serving_crop_and_traversal_protection(tmp_path: Path) -> None:
    client = app.app.test_client()
    for bad_path in (
        '/photo_file/club100/..%2F..%2Fetc/test.jpg',
        '/photo_file/..%2Fclub100/meeting_1/test.jpg',
        '/video_file/club100/..%2F..%2Fetc/test.mp4',
        '/video_file/..%2Fclub100/meeting_1/test.mp4',
    ):
        assert client.get(bad_path, environ_base=LOCAL_ENV).status_code == 400

    media_dir = tmp_path / 'media'
    meeting_media = media_dir / 'club100' / '2026_05_24_whilton'
    video_dir = meeting_media / 'video'
    photo_sub = meeting_media / 'photo' / 'Heat 1'
    video_dir.mkdir(parents=True)
    photo_sub.mkdir(parents=True)

    (video_dir / 'race.mp4').write_bytes(b'dummy video content')
    PILImage.new('RGB', (80, 40), color='red').save(photo_sub / 'pic.jpg', 'JPEG')

    other_meeting = media_dir / 'other_league' / '2026_05_24_other'
    other_meeting.mkdir(parents=True)
    secret_vid = other_meeting / 'secret.mp4'
    secret_vid.write_bytes(b'secret video')
    secret_pic = other_meeting / 'secret.jpg'
    PILImage.new('RGB', (20, 20), color='blue').save(secret_pic, 'JPEG')
    os.symlink(secret_vid, video_dir / 'link.mp4')
    os.symlink(secret_pic, photo_sub / 'link.jpg')

    keys = {
        'denied': {'see_videos': False, 'see_photos': False, 'see_leagues': ['*']},
        'allowed': {'see_videos': True, 'see_photos': True, 'see_leagues': ['*']},
    }
    with patch.dict(database.config, {'media_dir': str(media_dir)}):
        with patch('auth.load_keys', return_value=keys):
            client.set_cookie('auth_key', 'denied')
            assert client.get('/video_file/club100/2026_05_24_whilton/race.mp4', environ_base=REMOTE_ENV).status_code == 403  # noqa: E501
            assert client.get('/photo_file/club100/2026_05_24_whilton/pic.jpg', environ_base=REMOTE_ENV).status_code == 403  # noqa: E501
            assert client.get(
                '/photo_crop?league=club100&meeting_folder=2026_05_24_whilton&filename=pic.jpg',
                environ_base=REMOTE_ENV,
            ).status_code == 403

            client.set_cookie('auth_key', 'allowed')
            res_vid = client.get('/video_file/club100/2026_05_24_whilton/race.mp4', environ_base=REMOTE_ENV)
            assert res_vid.status_code == 200 and res_vid.data == b'dummy video content'
            assert client.get('/video_file/club100/2026_05_24_whilton/missing.mp4', environ_base=REMOTE_ENV).status_code == 404  # noqa: E501
            assert client.get('/video_file/club100/2026_05_24_whilton/link.mp4', environ_base=REMOTE_ENV).status_code == 404  # noqa: E501

            res_photo = client.get('/photo_file/club100/2026_05_24_whilton/pic.jpg', environ_base=REMOTE_ENV)
            assert res_photo.status_code == 200 and len(res_photo.data) > 0
            assert client.get('/photo_file/club100/2026_05_24_whilton/missing.jpg', environ_base=REMOTE_ENV).status_code == 404  # noqa: E501
            assert client.get('/photo_file/club100/2026_05_24_whilton/link.jpg', environ_base=REMOTE_ENV).status_code == 404  # noqa: E501

            # photo_crop validation and JPEG output dimensions (including narrow crop <36px)
            assert client.get('/photo_crop?league=club100', environ_base=REMOTE_ENV).status_code == 400
            for bad_crop in (
                '/photo_crop?league=club100&meeting_folder=2026_05_24_whilton&filename=pic.jpg&x=bad',
                '/photo_crop?league=club100&meeting_folder=2026_05_24_whilton&filename=pic.jpg&x=nan',
                '/photo_crop?league=club100&meeting_folder=2026_05_24_whilton&filename=pic.jpg&w=inf',
                '/photo_crop?league=club100&meeting_folder=a/b&filename=pic.jpg',
            ):
                assert client.get(bad_crop, environ_base=REMOTE_ENV).status_code == 400
            assert client.get(
                '/photo_crop?league=club100&meeting_folder=2026_05_24_whilton&filename=missing.jpg',
                environ_base=REMOTE_ENV,
            ).status_code == 404

            for w_arg, h_arg, expected_size in (('0.5', '0.5', (40, 20)), ('0.25', '0.25', (20, 10))):
                res_crop = client.get(
                    f'/photo_crop?league=club100&meeting_folder=2026_05_24_whilton&filename=pic.jpg&x=0.1&y=0.2&w={w_arg}&h={h_arg}',  # noqa: E501
                    environ_base=REMOTE_ENV,
                )
                assert res_crop.status_code == 200 and res_crop.mimetype == 'image/jpeg'
                with PILImage.open(io.BytesIO(res_crop.data)) as cropped:
                    assert cropped.size == expected_size


def test_gallery_spherical_video_support(populated_db_conn: Any, tmp_path: Path) -> None:
    client = app.app.test_client()
    mock_keys = {'test_key': {'see_gallery': True, 'see_videos': True, 'see_leagues': ['*']}}

    with database.db.conn.cursor() as cur:
        cur.execute("""
            INSERT INTO videos (meeting_id, filename, start_time, end_time)
            VALUES ('bar/2026_05_24_radiator_springs', 'Practice/CAM_20261107114937_0001_D.mov',
                    '2026-05-24 10:20:00+00', '2026-05-24 10:30:00+00')
        """)
    database.db.conn.commit()

    fake_media = tmp_path / 'media'
    video_dir = fake_media / 'piston_cup' / '2026_05_24_radiator_springs' / 'video' / 'Practice'
    video_dir.mkdir(parents=True)
    (video_dir / 'video.json').write_text(
        json.dumps({
            'CAM_20261107114937_0001_D.mov': {
                'start': '2026-05-24T10:20:00+00:00',
                'end': '2026-05-24T10:30:00+00:00',
                'spherical': True,
            }
        }),
        encoding='utf-8',
    )

    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch.dict(database.config, {'media_dir': str(fake_media)}),
        patch.dict(gallery_handlers.config, {'media_dir': str(fake_media)}),
    ):
        client.set_cookie('auth_key', 'test_key')
        response = client.get('/gallery?league=piston_cup&meeting=2026-05-24', environ_base=REMOTE_ENV)
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert 'data-spherical="true"' in html and 'video-360-badge' in html and 'btn-360' in html


def test_gallery_photo_tags_filtering_and_scoping(populated_db_conn: Any) -> None:
    assert gallery_handlers._normalize_tags(['  Podium ', 'overtake', 'OVERTAKE', '', None, 42]) == [
        'overtake', 'Podium',
    ]
    assert gallery_handlers._parse_selected_tags([' Podium ', 'overtake', 'podium', '  ']) == [
        'Podium', 'overtake',
    ]

    with database.db.conn.cursor() as cur:
        cur.execute("SELECT id FROM photos WHERE filename = 'photo1.jpg'")
        p1_id = cur.fetchone()[0]

        cur.execute("""
            INSERT INTO photos (meeting_id, filename, taken_at, album, session_id)
            VALUES
                ('bar/2026_05_24_radiator_springs', 'photo_c1_a.jpg',
                 '2026-05-24 10:05:00+00', 'Cadet Heat 1', 's_cadet'),
                ('bar/2026_05_24_radiator_springs', 'photo_c1_b.jpg',
                 '2026-05-24 10:06:00+00', 'Cadet Heat 1', 's_cadet'),
                ('bar/2026_05_24_radiator_springs', 'photo_s2.jpg',
                 '2026-05-24 11:00:00+00', 'Senior Heat 1', 's_senior')
            RETURNING id, filename
        """)
        inserted = {fn: pid for pid, fn in cur.fetchall()}

        tag_rows = [
            (p1_id, 'Paddock'),
            (inserted['photo_c1_a.jpg'], 'Overtake'),
            (inserted['photo_c1_a.jpg'], 'Rain'),
            (inserted['photo_c1_a.jpg'], '<script>x</script>'),
            (inserted['photo_c1_b.jpg'], 'Overtake'),
            (inserted['photo_s2.jpg'], 'Podium'),
        ]
        for pid, tag in tag_rows:
            cur.execute('INSERT INTO photo_tags (photo_id, tag) VALUES (%s, %s)', (pid, tag))
    database.db.conn.commit()

    sessions = [
        RaceMetadata(
            league='piston_cup',
            class_name=['cadet'],
            track_name='Radiator Springs',
            session_name='Cadet Heat 1',
            meeting_name='Radiator Springs',
            meeting_dir='bar/2026_05_24_radiator_springs',
            meeting_folder='2026_05_24_radiator_springs',
            session_id='s_cadet',
            session_start_datetime='2026-05-24 10:05:00',
        ),
        RaceMetadata(
            league='piston_cup',
            class_name=['senior'],
            track_name='Radiator Springs',
            session_name='Senior Heat 1',
            meeting_name='Radiator Springs',
            meeting_dir='bar/2026_05_24_radiator_springs',
            meeting_folder='2026_05_24_radiator_springs',
            session_id='s_senior',
            session_start_datetime='2026-05-24 11:00:00',
        ),
    ]

    client = app.app.test_client()
    mock_keys = {'test_key': {'see_gallery': True, 'see_leagues': ['*']}}
    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('database.db.find_sessions', return_value=sessions),
    ):
        client.set_cookie('auth_key', 'test_key')

        # 1. Unfiltered meeting shows all meeting tags and renders .photo-tags on tagged cards
        resp_all = client.get('/gallery?league=piston_cup&meeting=2026-05-24', environ_base=REMOTE_ENV)
        assert resp_all.status_code == 200
        html_all = resp_all.get_data(as_text=True)
        assert 'id="tag-filter-row"' in html_all
        for tag in ('Overtake', 'Paddock', 'Podium', 'Rain'):
            assert f'data-tag="{tag}"' in html_all
        assert '<script>x</script>' not in html_all
        assert '&lt;script&gt;x&lt;/script&gt;' in html_all
        assert 'data-filename="video1.mp4"' in html_all

        # 2. Tag chip list is scoped by class and album (session)
        resp_class = client.get(
            '/gallery?league=piston_cup&meeting=2026-05-24&class=cadet',
            environ_base=REMOTE_ENV,
        )
        html_class = resp_class.get_data(as_text=True)
        assert 'data-tag="Overtake"' in html_class
        assert 'data-tag="Rain"' in html_class
        assert 'data-tag="Podium"' not in html_class

        resp_album = client.get(
            '/gallery?league=piston_cup&meeting=2026-05-24&album=Senior+Heat+1',
            environ_base=REMOTE_ENV,
        )
        html_album = resp_album.get_data(as_text=True)
        assert 'data-tag="Podium"' in html_album
        assert 'data-tag="Overtake"' not in html_album
        assert 'data-tag="Paddock"' not in html_album

        # 3. Single-tag filtering hides non-matching photos & videos while keeping session tags
        resp_single = client.get(
            '/gallery?league=piston_cup&meeting=2026-05-24&album=Cadet+Heat+1&tag=Rain',
            environ_base=REMOTE_ENV,
        )
        html_single = resp_single.get_data(as_text=True)
        assert 'data-filename="photo_c1_a.jpg"' in html_single
        assert 'data-filename="photo_c1_b.jpg"' not in html_single
        assert 'data-filename="video1.mp4"' not in html_single
        assert 'data-tag="Overtake"' in html_single
        assert 'class="tag-filter-chip active"' in html_single

        # 4. Multi-tag filtering uses AND logic and marks both chips active
        resp_multi = client.get(
            '/gallery?league=piston_cup&meeting=2026-05-24&tag=Overtake&tag=Rain',
            environ_base=REMOTE_ENV,
        )
        html_multi = resp_multi.get_data(as_text=True)
        assert 'data-filename="photo_c1_a.jpg"' in html_multi
        assert 'data-filename="photo_c1_b.jpg"' not in html_multi
        assert 'data-filename="photo1.jpg"' not in html_multi
        assert html_multi.count('class="tag-filter-chip active"') == 2

        # 5. Case-insensitive tag filter matching without duplicating chips
        resp_ci = client.get(
            '/gallery?league=piston_cup&meeting=2026-05-24&album=Cadet+Heat+1&tag=overtake',
            environ_base=REMOTE_ENV,
        )
        html_ci = resp_ci.get_data(as_text=True)
        assert 'data-filename="photo_c1_a.jpg"' in html_ci
        assert 'data-filename="photo_c1_b.jpg"' in html_ci
        assert html_ci.count('class="tag-filter-chip active"') == 1
        assert 'data-tag="overtake"' not in html_ci

        # 6. Tag absent from selected album shows no media but keeps active chip to clear
        resp_absent = client.get(
            '/gallery?league=piston_cup&meeting=2026-05-24&album=Senior+Heat+1&tag=Rain',
            environ_base=REMOTE_ENV,
        )
        html_absent = resp_absent.get_data(as_text=True)
        assert 'No media files found' in html_absent
        assert 'id="tag-filter-row"' in html_absent
        assert 'data-tag="Rain"' in html_absent
        assert 'class="tag-filter-chip active"' in html_absent

        # 7. Direct ?photo=... and ?video=... URLs override conflicting tag filters
        resp_direct_photo = client.get(
            '/gallery?league=piston_cup&meeting=2026-05-24&tag=Rain&photo=photo_s2.jpg',
            environ_base=REMOTE_ENV,
        )
        assert 'data-filename="photo_s2.jpg"' in resp_direct_photo.get_data(as_text=True)

        resp_direct_video = client.get(
            '/gallery?league=piston_cup&meeting=2026-05-24&tag=Rain&video=video1.mp4',
            environ_base=REMOTE_ENV,
        )
        assert 'data-filename="video1.mp4"' in resp_direct_video.get_data(as_text=True)

        # 8. Untagged meeting hides tag filter row
        resp_untagged = client.get('/gallery?league=rotax&meeting=2026-03-15', environ_base=REMOTE_ENV)
        assert resp_untagged.status_code == 200
        assert 'id="tag-filter-row"' not in resp_untagged.get_data(as_text=True)
