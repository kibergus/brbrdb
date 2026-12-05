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

"""Unit and Flask route ACL tests for auth.py and app.py security middleware."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pandas as pd

import app
import auth

REMOTE_ENV: dict[str, str] = {'REMOTE_ADDR': '192.168.1.100'}


def _find_cookie(resp: Any, name: str) -> str | None:
    return next((c for c in resp.headers.getlist('Set-Cookie') if f'{name}=' in c), None)


def _assert_auth_cookie_flags(cookie: str | None) -> None:
    assert cookie is not None
    lower = cookie.lower()
    for flag in ('secure', 'httponly', 'samesite=none', 'partitioned', 'path=/'):
        assert flag in lower
    assert f'Max-Age={app.COOKIE_MAX_AGE}' in cookie


def test_acl_upload_league_and_report_helpers() -> None:
    # Upload driver & league checks
    assert auth.can_upload_session_for_driver({'upload_sessions': {'drivers': ['*']}}, 'Driver A') is True
    assert auth.can_upload_session_for_driver({'upload_sessions': {'drivers': ['*']}}, 'Any Driver') is True
    assert auth.can_upload_session_for_driver({'upload_sessions': {'drivers': ['Driver A', 'Driver B']}}, 'Driver A') is True  # noqa: E501
    assert auth.can_upload_session_for_driver({'upload_sessions': {'drivers': ['Driver A', 'Driver B']}}, 'Driver B') is True  # noqa: E501
    assert auth.can_upload_session_for_driver({'upload_sessions': {'drivers': ['Driver A', 'Driver B']}}, 'Driver C') is False  # noqa: E501
    assert auth.can_upload_session_for_driver({}, 'Driver A') is False
    assert auth.can_upload_session_for_driver({'upload_sessions': None}, 'Driver A') is False
    assert auth.can_upload_session_for_driver({'upload_sessions': {'drivers': 'Alice'}}, 'li') is False
    assert auth.can_upload_session_for_driver({'upload_sessions': {'drivers': None}}, 'Driver A') is False

    assert auth.can_upload_session_for_league({'upload_sessions': {'leagues': ['*']}}, 'kartsim') is True
    assert auth.can_upload_session_for_league({'upload_sessions': {'leagues': ['*']}}, 'other') is True
    assert auth.can_upload_session_for_league({'upload_sessions': {'leagues': ['kartsim', 'rotax']}}, 'rotax') is True
    assert auth.can_upload_session_for_league({'upload_sessions': {'leagues': ['kartsim', 'rotax']}}, 'other') is False
    assert auth.can_upload_session_for_league({}, 'kartsim') is False
    assert auth.can_upload_session_for_league({'upload_sessions': {'leagues': 'kartsim'}}, 'kart') is False
    assert auth.can_upload_session_for_league({'upload_sessions': {'leagues': None}}, 'kartsim') is False

    # League visibility checks
    assert auth.can_see_league({'see_leagues': ['*']}, 'kartsim') is True
    assert auth.can_see_league({'see_leagues': ['*']}, 'any_other') is True
    assert auth.can_see_league({'see_leagues': ['kartsim', 'rotax']}, 'kartsim') is True
    assert auth.can_see_league({'see_leagues': ['kartsim', 'rotax']}, 'fkl') is False
    empty_acls: list[dict[str, Any]] = [{}, {'see_leagues': None}, {'see_leagues': []}]
    for empty_acl in empty_acls:
        assert auth.can_see_league(empty_acl, 'rotax') is False

    # Report management checks
    assert auth.can_manage_reports({'manage_reports': True}) is True
    assert auth.can_manage_reports({'manage_reports': False}) is False
    assert auth.can_manage_reports({'manage_reports': 'yes'}) is False
    assert auth.can_manage_reports({}) is False


def test_can_see_telemetry_unit() -> None:
    disabled_acls: list[dict[str, Any]] = [
        {}, {'see_telemetry': False}, {'see_telemetry': None}, {'see_telemetry': {}},
    ]
    for disabled_acl in disabled_acls:
        assert auth.can_see_telemetry(disabled_acl) is False

    assert auth.can_see_telemetry({'see_telemetry': True}) is True
    assert auth.can_see_telemetry({'see_telemetry': True}, league='kartsim', driver='Alicia') is True

    acl_no_driver: dict[str, Any] = {'see_telemetry': {'leagues': ['kartsim']}}
    assert auth.can_see_telemetry(acl_no_driver) is True
    assert auth.can_see_telemetry(acl_no_driver, league='kartsim') is True
    assert auth.can_see_telemetry(acl_no_driver, league='kartsim', driver='Alicia') is True
    assert auth.can_see_telemetry(acl_no_driver, league='rotax', driver='Alicia') is False

    acl_list: dict[str, Any] = {'see_telemetry': ['kartsim']}
    assert auth.can_see_telemetry(acl_list, league='kartsim') is True
    assert auth.can_see_telemetry(acl_list, league='kartsim', driver='Any') is True
    assert auth.can_see_telemetry(acl_list, league='rotax') is False

    acl_driver_scoped: dict[str, Any] = {
        'see_telemetry': {'drivers': ['Alicia Waterhouse', 'Harrison Outram'], 'leagues': ['kartsim']}
    }
    assert auth.can_see_telemetry(acl_driver_scoped, league='kartsim', driver='Alicia Waterhouse') is True
    assert auth.can_see_telemetry(acl_driver_scoped, league='kartsim', driver='Other Driver') is False
    assert auth.can_see_telemetry(acl_driver_scoped, league='rotax', driver='Alicia Waterhouse') is False

    acl_singular: dict[str, Any] = {'see_telemetry': {'driver': 'Alicia Waterhouse', 'league': 'kartsim'}}
    assert auth.can_see_telemetry(acl_singular, league='kartsim', driver='Alicia Waterhouse') is True
    assert auth.can_see_telemetry(acl_singular, league='kartsim', driver='Other') is False

    # Fail closed on explicit empty or non-list drivers
    assert auth.can_see_telemetry({'see_telemetry': {'leagues': ['kartsim'], 'drivers': None}}) is False
    assert auth.can_see_telemetry({'see_telemetry': {'leagues': ['kartsim'], 'drivers': []}}) is False


def test_get_current_key_acl_and_author() -> None:
    keys = {
        'k1': {'comment': 'Driver K', 'see_leagues': ['kartsim']},
        'admin': {'comment': 'Kibergus', 'see_leagues': ['*']},
        '': {'comment': 'Public', 'see_leagues': ['rotax']},
    }
    with patch('auth.load_keys', return_value=keys):
        # get_current_key extraction across header, query param, cookie, Bearer, and precedence
        with app.app.test_request_context('/?key=qkey', headers={'X-API-Key': 'hkey'}):
            assert auth.get_current_key() == 'hkey'
        with app.app.test_request_context('/?key= qkey '):
            assert auth.get_current_key() == 'qkey'
        with app.app.test_request_context('/', headers={'Cookie': 'auth_key=ckey'}):
            assert auth.get_current_key() == 'ckey'
        with app.app.test_request_context('/', headers={'Authorization': 'Bearer bkey'}):
            assert auth.get_current_key() == 'bkey'
        with app.app.test_request_context('/', headers={'Authorization': 'bearer bkey'}):
            assert auth.get_current_key() == 'bkey'
        with app.app.test_request_context('/', headers={'X-API-Key': '   ', 'Authorization': 'Bearer bkey'}):
            assert auth.get_current_key() == 'bkey'
        with app.app.test_request_context('/'):
            assert auth.get_current_key() is None

        # get_current_acl and get_current_author across authenticated, bad key, localhost, anonymous, and CLI
        with app.app.test_request_context('/', headers={'X-API-Key': 'k1'}, environ_base=REMOTE_ENV):
            assert auth.get_current_acl() == keys['k1']
            assert auth.get_current_author() == ('k1', 'Driver K')

        with app.app.test_request_context('/', headers={'X-API-Key': 'unknown'}, environ_base={'REMOTE_ADDR': '127.0.0.1'}):  # noqa: E501
            assert auth.get_current_acl() == {}
            assert auth.get_current_author() == ('anonymous', 'Anonymous')

        with app.app.test_request_context('/', environ_base={'REMOTE_ADDR': '127.0.0.1'}):
            local_acl = auth.get_current_acl()
            assert local_acl['manage_reports'] is True and local_acl['see_drivers'] is True
            assert auth.get_current_author() == ('admin', 'Kibergus')

        with app.app.test_request_context('/', environ_base=REMOTE_ENV):
            assert auth.get_current_acl() == keys['']
            assert auth.get_current_author() == ('', 'Public')

        assert auth.get_current_author() == ('admin', 'Kibergus')

    with patch('auth.load_keys', return_value={}):
        with app.app.test_request_context('/', environ_base={'REMOTE_ADDR': '127.0.0.1'}):
            assert auth.get_current_author() == ('localhost', 'Localhost')
        with app.app.test_request_context('/', environ_base=REMOTE_ENV):
            assert auth.get_current_acl() == {}
            assert auth.get_current_author() == ('anonymous', 'Anonymous')
        assert auth.get_current_author() == ('localhost', 'Localhost')


def test_unauthenticated_remote_access_and_public_bypasses() -> None:
    client = app.app.test_client()
    with patch('auth.load_keys', return_value={}):
        resp_drivers = client.get('/drivers', environ_base=REMOTE_ENV)
        assert resp_drivers.status_code == 302 and '/auth' in resp_drivers.headers['Location']

        resp_api = client.get('/api/telemetry', environ_base=REMOTE_ENV)
        assert resp_api.status_code == 401
        assert resp_api.get_json() == {'error': 'Unauthorized: Invalid or missing API key.'}

        assert client.get('/static/style.css', environ_base=REMOTE_ENV).status_code == 200
        assert client.get('/settings', environ_base=REMOTE_ENV).status_code == 200
        assert client.get('/auth_builder', environ_base=REMOTE_ENV).status_code == 200
        resp_save = client.post('/save_settings', data={'hero_pilot': 'Test Pilot'}, environ_base=REMOTE_ENV)
        assert resp_save.status_code == 302


def test_anonymous_user_acl() -> None:
    client = app.app.test_client()
    mock_keys = {
        '': {
            'comment': 'Anonymous',
            'see_videos': False,
            'see_gallery': False,
            'see_telemetry': False,
            'see_drivers': False,
            'see_leagues': ['*'],
            'upload_sessions': {},
        },
        'user_key': {
            'see_videos': True,
            'see_gallery': True,
            'see_telemetry': True,
            'see_drivers': True,
            'see_leagues': ['*'],
            'upload_sessions': {},
        },
    }
    with patch('auth.load_keys', return_value=mock_keys):
        assert client.get('/league', environ_base=REMOTE_ENV).status_code == 200
        assert client.get('/drivers', environ_base=REMOTE_ENV).status_code == 403
        assert client.get('/telemetry/rotax/cadet/2026-03-15/Llandow', environ_base=REMOTE_ENV).status_code == 403

        client.set_cookie('auth_key', 'user_key')
        assert client.get('/drivers', environ_base=REMOTE_ENV).status_code == 200


def test_see_drivers_permission() -> None:
    client = app.app.test_client()
    mock_keys = {
        'no_drivers_key': {'see_drivers': False, 'see_leagues': ['*']},
        'has_drivers_key': {'see_drivers': True, 'see_leagues': ['*']},
    }
    with patch('auth.load_keys', return_value=mock_keys):
        client.set_cookie('auth_key', 'no_drivers_key')
        for path in ('/drivers', '/driver/Alexey', '/driver_plot/Alexey.png', '/driver_percentile_plot/Alexey.png'):
            assert client.get(path, environ_base=REMOTE_ENV).status_code == 403

        resp_about = client.get('/about', environ_base=REMOTE_ENV)
        assert resp_about.status_code == 200 and 'Drivers' not in resp_about.get_data(as_text=True)

        client.set_cookie('auth_key', 'has_drivers_key')
        assert client.get('/drivers', environ_base=REMOTE_ENV).status_code == 200
        resp_about_ok = client.get('/about', environ_base=REMOTE_ENV)
        assert resp_about_ok.status_code == 200 and 'Drivers' in resp_about_ok.get_data(as_text=True)


def test_see_leagues_permission() -> None:
    client = app.app.test_client()
    mock_keys = {
        'rotax_only_key': {'see_leagues': ['rotax'], 'see_drivers': True},
        'no_leagues_key': {'see_leagues': [], 'see_drivers': True},
        'all_leagues_key': {'see_leagues': ['*'], 'see_drivers': True},
    }
    with patch('auth.load_keys', return_value=mock_keys):
        client.set_cookie('auth_key', 'rotax_only_key')
        assert client.get('/league/rotax', environ_base=REMOTE_ENV).status_code != 403
        assert client.get('/league/kartsim/last', environ_base=REMOTE_ENV).status_code == 403
        assert client.get('/meeting/kartsim/cadet/2026-05-10/Rowrah', environ_base=REMOTE_ENV).status_code == 403
        for plot_path in (
            '/gap_plot.png?session=kartsim/cadet/2026-05-10/Rowrah/s1',
            '/combined_plot.png?session=kartsim/cadet/2026-05-10/Rowrah/s1',
        ):
            assert client.get(plot_path, environ_base=REMOTE_ENV).status_code == 403

        with (
            patch('database.db.list_leagues', return_value=['rotax', 'kartsim']),
            patch('database.db.load', return_value=pd.DataFrame()) as mock_load,
        ):
            resp_drv = client.get('/driver_plot/Alexey.png', environ_base=REMOTE_ENV)
            assert resp_drv.status_code == 404
            assert mock_load.call_args.kwargs['leagues'] == ('rotax',)

        resp_league_list = client.get('/league', environ_base=REMOTE_ENV)
        assert resp_league_list.status_code == 200 and 'KartSim' not in resp_league_list.get_data(as_text=True)

        client.set_cookie('auth_key', 'no_leagues_key')
        assert client.get('/driver_plot/Alexey.png', environ_base=REMOTE_ENV).status_code == 403
        assert client.get('/driver_percentile_plot/Alexey.png', environ_base=REMOTE_ENV).status_code == 403

        client.set_cookie('auth_key', 'all_leagues_key')
        assert client.get('/league/kartsim/last', environ_base=REMOTE_ENV).status_code != 403


def test_see_telemetry_routes_and_visibility() -> None:
    client = app.app.test_client()
    mock_keys = {
        'no_telemetry_key': {'see_telemetry': False, 'see_leagues': ['*']},
        'has_telemetry_key': {'see_telemetry': True, 'see_leagues': ['*']},
        'telemetry_rotax_only_leagues': {'see_telemetry': True, 'see_leagues': ['rotax']},
        'kartsim_only_key': {'see_telemetry': {'leagues': ['kartsim']}, 'see_leagues': ['*']},
        'rotax_only_key': {'see_telemetry': {'leagues': ['rotax']}, 'see_leagues': ['*']},
    }
    with patch('auth.load_keys', return_value=mock_keys):
        client.set_cookie('auth_key', 'no_telemetry_key')
        for path in (
            '/api/telemetry',
            '/telemetry/rotax/cadet/2026-03-15/Llandow',
            '/telemetry/kartsim/cadet/2026-05-10/Rowrah',
        ):
            assert client.get(path, environ_base=REMOTE_ENV).status_code == 403

        resp_no_tel = client.get('/league', environ_base=REMOTE_ENV)
        assert resp_no_tel.status_code == 200 and 'KartSim' not in resp_no_tel.get_data(as_text=True)

        client.set_cookie('auth_key', 'has_telemetry_key')
        resp_has_tel = client.get('/league', environ_base=REMOTE_ENV)
        assert resp_has_tel.status_code == 200 and 'KartSim' in resp_has_tel.get_data(as_text=True)

        # Telemetry access is guided by see_telemetry regardless of see_leagues
        client.set_cookie('auth_key', 'telemetry_rotax_only_leagues')
        assert client.get('/telemetry/kartsim/cadet/2026-05-10/Rowrah', environ_base=REMOTE_ENV).status_code != 403

        # Structured per-league telemetry scoping
        client.set_cookie('auth_key', 'kartsim_only_key')
        assert client.get('/telemetry/kartsim/cadet/2026-05-10/Rowrah', environ_base=REMOTE_ENV).status_code != 403
        assert client.get('/telemetry/rotax/cadet/2026-03-15/Llandow', environ_base=REMOTE_ENV).status_code == 403

        client.set_cookie('auth_key', 'rotax_only_key')
        assert client.get('/telemetry/rotax/cadet/2026-03-15/Llandow', environ_base=REMOTE_ENV).status_code != 403
        assert client.get('/telemetry/kartsim/cadet/2026-05-10/Rowrah', environ_base=REMOTE_ENV).status_code == 403


def test_gallery_restricted() -> None:
    client = app.app.test_client()
    mock_keys = {
        'no_gallery_key': {'see_gallery': False, 'see_leagues': ['*']},
        'has_gallery_key': {'see_gallery': True, 'see_leagues': ['*']},
    }
    with patch('auth.load_keys', return_value=mock_keys):
        client.set_cookie('auth_key', 'no_gallery_key')
        response = client.get('/gallery?league=fat_regional&meeting=2026-06-13', environ_base=REMOTE_ENV)
        assert response.status_code == 403
        html = response.get_data(as_text=True)
        assert 'athletes' in html.lower() and 'parents' in html.lower() and 'brbrdb@kibergus.com' in html

        resp_about = client.get('/about', environ_base=REMOTE_ENV)
        assert resp_about.status_code == 200
        about_html = resp_about.get_data(as_text=True)
        assert 'Gallery' in about_html and 'href="/gallery"' in about_html

        client_anon = app.app.test_client()
        resp_anon_gallery = client_anon.get('/gallery', environ_base=REMOTE_ENV)
        assert resp_anon_gallery.status_code == 403 and 'athletes' in resp_anon_gallery.get_data(as_text=True).lower()
        assert client_anon.get('/about', environ_base=REMOTE_ENV).status_code == 200

        client.set_cookie('auth_key', 'has_gallery_key')
        assert client.get('/gallery?league=fat_regional&meeting=2026-06-13', environ_base=REMOTE_ENV).status_code != 403


def test_cookie_flags_and_sliding_refresh() -> None:
    mock_keys = {'test_key': {'see_videos': True, 'see_telemetry': True}}
    client = app.app.test_client()
    original_debug = app.app.debug
    try:
        with patch('auth.load_keys', return_value=mock_keys):
            for debug_mode in (True, False):
                app.app.debug = debug_mode
                _assert_auth_cookie_flags(_find_cookie(client.get('/auth?key=test_key'), auth.AUTH_COOKIE))

                resp_save = client.post(
                    '/save_settings',
                    data={'hero_pilot': 'Pilot A', 'disabled_hero': 'Pilot B'},
                )
                hero_cookie = _find_cookie(resp_save, 'hero_pilot')
                disabled_cookie = _find_cookie(resp_save, 'disabled_heroes')
                assert hero_cookie is not None and disabled_cookie is not None
                assert f'Max-Age={app.COOKIE_MAX_AGE}' in hero_cookie
                assert f'Max-Age={app.COOKIE_MAX_AGE}' in disabled_cookie
                assert ('secure' in hero_cookie.lower()) is (not debug_mode)
                assert ('secure' in disabled_cookie.lower()) is (not debug_mode)

            # POST /auth & sliding refresh via after_request preserve auth cookie flags
            resp_post = client.post('/auth', data={'key': 'test_key', 'next': '/telemetry/track'})
            _assert_auth_cookie_flags(_find_cookie(resp_post, auth.AUTH_COOKIE))

            client_refresh = app.app.test_client()
            client_refresh.set_cookie('auth_key', 'test_key')
            client_refresh.set_cookie('hero_pilot', 'Driver A')
            resp_tel = client_refresh.get('/telemetry/track')
            _assert_auth_cookie_flags(_find_cookie(resp_tel, auth.AUTH_COOKIE))

            resp_about = client_refresh.get('/about', environ_base=REMOTE_ENV)
            assert _find_cookie(resp_about, auth.AUTH_COOKIE) is not None
            assert _find_cookie(resp_about, 'hero_pilot') is not None
            assert _find_cookie(resp_about, 'disabled_heroes') is None

            # Static requests do NOT refresh cookies
            assert _find_cookie(client_refresh.get('/static/style.css', environ_base=REMOTE_ENV), auth.AUTH_COOKIE) is None  # noqa: E501

            # Moving Driver A from active to disabled updates both cookies
            client_refresh.set_cookie('disabled_heroes', '')
            resp_moved = client_refresh.post('/save_settings', data={'disabled_hero': 'Driver A'})
            moved_hero = _find_cookie(resp_moved, 'hero_pilot')
            moved_disabled = _find_cookie(resp_moved, 'disabled_heroes')
            assert moved_hero is not None and 'Driver A' not in moved_hero
            assert moved_disabled is not None and 'Driver' in moved_disabled and 'A' in moved_disabled
    finally:
        app.app.debug = original_debug


def test_auth_redirects() -> None:
    client = app.app.test_client()
    with patch('auth.load_keys', return_value={'test_key': {'see_videos': True}}):
        cases = [
            ('/auth?key=test_key', '/'),
            ('/auth?key=test_key&next=/auth', '/'),
            ('/auth?key=test_key&next=/some-other-safe-path', '/some-other-safe-path'),
            ('/auth?key=test_key&next=http://evil.com', '/'),
        ]
        for url, expected_loc in cases:
            resp = client.get(url)
            assert resp.status_code == 302 and resp.headers['Location'] == expected_loc


def test_app_security_baseline() -> None:
    assert app.app.secret_key is not None and len(app.app.secret_key) > 0

    client = app.app.test_client()
    resp_static = client.get('/static/style.css')
    assert resp_static.headers.get('X-Content-Type-Options') == 'nosniff'
    csp = resp_static.headers.get('Content-Security-Policy', '')
    assert "frame-ancestors 'self' vscode-webview: plugin: http://localhost:* http://127.0.0.1:*;" in csp
    assert resp_static.headers.get('X-Frame-Options') is None
    assert resp_static.headers.get('Referrer-Policy') == 'strict-origin-when-cross-origin'

    with patch('auth.load_keys', return_value={'telemetry_user_key_123': {'see_telemetry': True}}):
        client.set_cookie('auth_key', 'telemetry_user_key_123')
        resp_about = client.get('/about', environ_base=REMOTE_ENV)
        assert resp_about.status_code == 200
        assert 'The installer will ask for an API key; your key is <code>telemetry_user_key_123</code>' in resp_about.get_data(as_text=True)  # noqa: E501


def test_session_view_telemetry_button_acl() -> None:
    client = app.app.test_client()
    mock_keys = {
        'no_tel_key': {'see_telemetry': False, 'see_leagues': ['*']},
        'has_tel_key': {'see_telemetry': {'leagues': ['club100_south']}, 'see_leagues': ['*']},
    }
    mock_df = pd.DataFrame([{
        'SessionID': 'practice_1',
        'Name': 'Driver 1',
        'Lap': 1,
        'LapTime': '1:00.000',
        'LapTimeSeconds': 60.0,
        'LapTimeDeleted': False,
        'Pos': 1,
        'PositionsGained': 0,
        'SessionName': 'Practice 1',
        'DateTime': '2026-08-02 11:00:00',
    }])
    session_stub = SimpleNamespace(
        meeting_dir='/dummy',
        session_id='practice_1',
        session_start_datetime='2026-08-02 11:00',
    )
    with (
        patch('auth.load_keys', return_value=mock_keys),
        patch('app.db.find_sessions', return_value=[session_stub]),
        patch('app.db.has_telemetry', return_value=True),
        patch('app.db.load', return_value=mock_df),
        patch('app.db.load_penalties', return_value=pd.DataFrame()),
        patch('app.db.get_overlapping_videos', return_value=[]),
    ):
        url = '/session/club100_south/cadet_lw/2026-08-02/Llandow/practice_1'
        client.set_cookie('auth_key', 'no_tel_key')
        resp_no_tel = client.get(url, environ_base=REMOTE_ENV)
        assert resp_no_tel.status_code == 200 and 'Telemetry' not in resp_no_tel.get_data(as_text=True)

        client.set_cookie('auth_key', 'has_tel_key')
        resp_has_tel = client.get(url, environ_base=REMOTE_ENV)
        assert resp_has_tel.status_code == 200 and 'Telemetry' in resp_has_tel.get_data(as_text=True)
