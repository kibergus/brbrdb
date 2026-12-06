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

"""Unit tests for core Flask helpers, championship augmentation, aliases, and KartSim route views."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import contextlib
from http.cookies import SimpleCookie
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

from flask import render_template
import pandas as pd
import pytest

import aliases
import app
from race_tools import sanitize


def _make_session(
    session_id: str = 's1',
    session_name: str = 'Practice',
    date: str = '2026-08-29',
    track_name: str = 'Clay Pigeon',
    track_conditions: str = 'Dry',
    session_start_datetime: str = '2026-08-29 14:59',
    class_name: list[str] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        session_id=session_id,
        session_name=session_name,
        date=date,
        track_name=track_name,
        track_conditions=track_conditions,
        session_start_datetime=session_start_datetime,
        class_name=class_name if class_name is not None else ['cadet'],
    )


def _kartsim_df(rows: list[dict[str, Any]]) -> pd.DataFrame:
    defaults = {
        'League': 'kartsim',
        'Class': 'iame_waterswift_restricted_cadet_uk',
        'Name': 'Test Driver',
    }
    return pd.DataFrame([{**defaults, **row} for row in rows])


@contextlib.contextmanager
def _patch_kartsim_env(
    hero_names: list[str],
    df: pd.DataFrame | None = None,
    meetings: list[tuple[str, str, str]] | None = None,
    sessions: list[SimpleNamespace] | None = None,
    find_sessions_side_effect: Callable[..., list[SimpleNamespace]] | None = None,
    keys: dict[str, Any] | None = None,
) -> Iterator[Any]:
    find_patch = (
        patch('app.db.find_sessions', side_effect=find_sessions_side_effect)
        if find_sessions_side_effect is not None
        else patch('app.db.find_sessions', return_value=sessions or [])
    )
    keys_patch = (
        patch('auth.load_keys', return_value=keys)
        if keys is not None
        else contextlib.nullcontext()
    )
    with (
        patch('plot_handlers.get_hero_names', return_value=hero_names),
        patch('app.db.load', return_value=df if df is not None else pd.DataFrame()),
        patch('app.db.list_meetings', return_value=meetings or []),
        find_patch as mock_find,
        keys_patch,
    ):
        yield mock_find


@contextlib.contextmanager
def _patch_championship_db(
    meetings: list[tuple[str, str, str]],
    find_sessions_side_effect: Callable[..., list[SimpleNamespace]] | None = None,
    load_side_effect: Callable[..., pd.DataFrame] | None = None,
    load_df: pd.DataFrame | None = None,
) -> Iterator[None]:
    find_patch = (
        patch('app.db.find_sessions', side_effect=find_sessions_side_effect)
        if find_sessions_side_effect is not None
        else patch('app.db.find_sessions', return_value=[])
    )
    load_patch = (
        patch('app.db.load', side_effect=load_side_effect)
        if load_side_effect is not None
        else patch('app.db.load', return_value=load_df if load_df is not None else pd.DataFrame())
    )
    with patch('app.db.list_meetings', return_value=meetings), find_patch, load_patch:
        yield


def test_parse_and_format_time() -> None:
    assert sanitize.parse_time('10.500') == 10.5
    assert sanitize.parse_time('1:10.500') == 70.5
    assert sanitize.parse_time('1:22.24') == 82.24
    assert sanitize.parse_time(None) is None
    assert sanitize.parse_time('') is None
    assert sanitize.parse_time('invalid') is None

    assert app.format_time(None) == 'N/A'
    assert app.format_time(float('nan')) == 'N/A'
    assert app.format_time(0) == '-'
    assert app.format_time(10.5) == '10.500'
    assert app.format_time(70.5) == '1:10.500'


def test_calculate_gaps() -> None:
    final_drivers: list[dict[str, Any]] = [
        {'name': 'Leader', 'pos': '1', 'gap_raw': None, 'best_lap_raw': 60.0},
        {'name': 'Second', 'pos': '2', 'gap_raw': '0.500', 'best_lap_raw': 60.1},
        {'name': 'Third', 'pos': '3', 'gap_raw': '1.200', 'best_lap_raw': 60.2},
        {'name': 'Slow', 'pos': '4', 'gap_raw': '1:10.000', 'best_lap_raw': 70.0},
        {'name': 'DNF', 'pos': 'DNF', 'gap_raw': None, 'best_lap_raw': 60.5},
    ]
    app.calculate_gaps(final_drivers, is_final=True)
    assert [(d['gap_leader'], d['gap_next']) for d in final_drivers] == [
        ('-', '-'),
        (' 0.500', ' 0.500'),
        (' 1.200', ' 0.700'),
        ('1:10.000', '1:08.800'),
        ('-', '-'),
    ]

    practice_drivers: list[dict[str, Any]] = [
        {'name': 'Leader', 'pos': '1', 'best_lap_raw': 60.0},
        {'name': 'Second', 'pos': '2', 'best_lap_raw': 60.5},
        {'name': 'Third', 'pos': '3', 'best_lap_raw': 61.2},
        {'name': 'OutOfOrder', 'pos': '4', 'best_lap_raw': 60.8},
        {'name': 'NoTime', 'pos': '5', 'best_lap_raw': float('nan')},
    ]
    app.calculate_gaps(practice_drivers, is_final=False)
    assert [(d['gap_leader'], d['gap_next']) for d in practice_drivers] == [
        ('-', '-'),
        (' 0.500', ' 0.500'),
        (' 1.200', ' 0.700'),
        (' 0.800', '-'),
        ('-', '-'),
    ]


def test_get_session_results() -> None:
    assert app._get_session_results(pd.DataFrame(), None) == {}

    for col_name in ('ChampPoints', 'CPts'):
        df = pd.DataFrame([
            {'SessionID': 'sess_1', 'Name': 'Driver A', 'Pos': 1, col_name: 25.0},
            {'SessionID': 'sess_1', 'Name': 'Driver B', 'Pos': 2, col_name: 18.0},
            {'SessionID': 'sess_1', 'Name': 'Driver C', 'Pos': 3, col_name: 'bad'},
            {'SessionID': 'other', 'Name': 'Ignored', 'Pos': 1, col_name: 99.0},
        ])
        results = app._get_session_results(df, 'sess_1')
        assert set(results.keys()) == {'Driver A', 'Driver B', 'Driver C'}
        assert results['Driver A'] == {'points': '25', 'pos': '1', 'preliminary': True}
        assert results['Driver B'] == {'points': '18', 'pos': '2', 'preliminary': True}
        assert results['Driver C'] == {'points': '0', 'pos': '3', 'preliminary': True}


def test_augment_championship_data_filtering() -> None:
    meetings = [
        ('cadet', '2026-04-04', 'Shenington'),
        ('cadet', '2026-05-02', 'Dunkeswell'),
        ('cadet', '2026-05-03', 'Dunkeswell'),  # Practice only (excluded from rounds)
        ('cadet', '2026-05-23', 'Rowrah'),
    ]
    sessions_by_date = {
        '2026-04-04': [_make_session('pf1', 'Pre-Final'), _make_session('f1', 'Final')],
        '2026-05-02': [_make_session('pf2', 'Pre-Final'), _make_session('f2', 'Final')],
        '2026-05-03': [_make_session('p3', 'Practice 1')],
        '2026-05-23': [_make_session('sess_f_rowrah', 'Final')],
    }
    df_rowrah = pd.DataFrame([
        {'SessionID': 'sess_f_rowrah', 'Name': 'Driver A', 'Pos': 1, 'ChampPoints': 25.0},
        {'SessionID': 'sess_f_rowrah', 'Name': 'Driver B', 'Pos': 2, 'ChampPoints': 18.0},
    ])
    championship: dict[str, Any] = {
        'standings': [
            {
                'name': 'Driver A',
                'total_all_rounds': '43',
                'rounds': {
                    'R1': {'PF': {'points': '8', 'pos': '1'}, 'F': {'points': '25', 'pos': '1'}},
                    'R2': {'PF': {'points': '10', 'pos': '1'}},
                    'R3': {'PF': {'points': '', 'pos': ''}, 'F': {'points': '', 'pos': ''}},
                },
            },
            {
                'name': 'Driver B',
                'total_all_rounds': '18',
                'rounds': {
                    'R1': {'PF': {'points': '0', 'pos': ''}, 'F': {'points': '18', 'pos': '2'}},
                    'R2': {'PF': {'points': '0', 'pos': ''}},
                    'R3': {'PF': {'points': '', 'pos': ''}, 'F': {'points': '', 'pos': ''}},
                },
            },
        ]
    }
    with _patch_championship_db(
        meetings,
        find_sessions_side_effect=lambda leagues, classes, date, track: sessions_by_date.get(date, []),
        load_side_effect=lambda leagues, classes, date, track: df_rowrah if date == '2026-05-23' else pd.DataFrame(),
    ):
        app.augment_championship_data(championship, 'fat_pro', 'cadet', '2026')

    standings = cast(list[dict[str, Any]], championship['standings'])
    assert standings[0]['rounds']['R3']['F']['points'] == '25'
    assert standings[0]['rounds']['R3']['F']['pos'] == '1'
    assert standings[1]['rounds']['R3']['F']['points'] == '18'
    assert standings[1]['rounds']['R3']['F']['pos'] == '2'


def test_augment_championship_data_all_drivers_and_provisional() -> None:
    meetings = [('cadet', '2026-04-10', 'Track A'), ('cadet', '2026-05-23', 'Track B')]
    df_may = pd.DataFrame([
        {'SessionID': 'sess_f_2026-05-23', 'Name': 'Driver A', 'Pos': 1, 'ChampPoints': 25.0},
    ])
    championship: dict[str, Any] = {
        'standings': [
            {
                'name': 'Driver A',
                'pts': '33',
                'total': '33',
                'rounds': {
                    'R1': {'PF': {'points': '8', 'pos': '1'}, 'F': {'points': '25', 'pos': '1'}},
                    'R2': {'PF': {'points': '', 'pos': ''}, 'F': {'points': '', 'pos': ''}},
                },
            },
            {
                'name': 'Driver B',
                'pts': '18',
                'total': '18',
                'rounds': {
                    'R1': {'PF': {'points': '0', 'pos': ''}, 'F': {'points': '18', 'pos': '2'}},
                    'R2': {'PF': {'points': '', 'pos': ''}, 'F': {'points': '', 'pos': ''}},
                },
            },
        ]
    }
    with _patch_championship_db(
        meetings,
        find_sessions_side_effect=lambda leagues, classes, date, track: [_make_session(f'sess_f_{date}', 'Final')],
        load_side_effect=lambda leagues, classes, date, track: df_may if date == '2026-05-23' else pd.DataFrame(),
    ):
        app.augment_championship_data(championship, 'fat_pro', 'cadet', '2026')

    standings = cast(list[dict[str, Any]], championship['standings'])
    assert standings[0]['name'] == 'Driver A'
    assert standings[0]['total_all_rounds'] == '58'
    assert standings[0]['total_all_rounds_official'] == '33'
    assert standings[0]['total_to_count'] == '58'
    assert standings[0]['total_to_count_official'] == '33'
    assert (standings[0]['gap_leader'], standings[0]['gap_next']) == ('-', '-')

    assert standings[1]['name'] == 'Driver B'
    assert standings[1]['total_all_rounds'] == '18'
    assert standings[1]['total_all_rounds_official'] == '18'
    assert standings[1]['total_to_count'] == '18'
    assert standings[1]['total_to_count_official'] == '18'
    assert (standings[1]['gap_leader'], standings[1]['gap_next']) == ('40', '40')


def test_augment_championship_data_drop_rounds() -> None:
    meetings = [
        ('cadet', '2026-04-10', 'Track A'),
        ('cadet', '2026-05-23', 'Track B'),
        ('cadet', '2026-06-15', 'Track C'),
    ]
    championship: dict[str, Any] = {
        'drop_rounds': 2,
        'standings': [
            {
                'name': 'Driver A',
                'pts': '60',
                'total': '60',
                'rounds': {
                    'R1': {'PF': {'points': '8'}, 'F': {'points': '25'}, 'BL': {'points': '1'}},
                    'R2': {'PF': {'points': '6'}, 'F': {'points': '18'}},
                    'R3': {'PF': {'points': ''}, 'F': {'points': ''}},  # Past missed -> dropped
                    'R4': {'PF': {'points': ''}, 'F': {'points': ''}},  # Future -> not dropped
                },
            }
        ],
    }
    empty_df = pd.DataFrame(columns=['SessionID', 'Name', 'Pos', 'ChampPoints'])
    with _patch_championship_db(
        meetings,
        find_sessions_side_effect=lambda leagues, classes, date, track: [_make_session(f'sess_f_{date}', 'Final')],
        load_df=empty_df,
    ):
        app.augment_championship_data(championship, 'fat_pro', 'cadet', '2026')

    driver_a = cast(list[dict[str, Any]], championship['standings'])[0]
    assert set(cast(list[str], championship['past_rounds'])) == {'R1', 'R2', 'R3'}
    assert driver_a['round_totals'] == {'R1': 34, 'R2': 24, 'R3': 0, 'R4': 0}
    assert set(driver_a['drop_rounds']) == {'R3', 'R2'}
    assert driver_a['max_points'] == '68'
    assert driver_a['est_points'] == '63'


def test_augment_championship_data_sort_by_total_to_count() -> None:
    championship: dict[str, Any] = {
        'drop_rounds': 2,
        'standings': [
            {
                'name': 'Driver LowCount HighAll',
                'total_to_count': '123',
                'total_all_rounds': '170',
                'rounds': {'R1': {'PF': {'points': '30'}}},
            },
            {
                'name': 'Driver HighCount LowAll',
                'total_to_count': '127',
                'total_all_rounds': '165',
                'rounds': {'R1': {'PF': {'points': '30'}}},
            },
        ],
    }
    empty_champ: dict[str, Any] = {'standings': []}
    app.augment_championship_data(empty_champ, 'fat_pro', 'cadet', '2026')
    assert empty_champ == {'standings': []}

    with _patch_championship_db([]):
        app.augment_championship_data(championship, 'fat_pro', 'cadet', '2026')

    standings = cast(list[dict[str, Any]], championship['standings'])
    assert (standings[0]['name'], standings[0]['pos'], standings[0]['gap_leader'], standings[0]['gap_next']) == (
        'Driver HighCount LowAll', '1', '-', '-'
    )
    assert (standings[1]['name'], standings[1]['pos'], standings[1]['gap_leader'], standings[1]['gap_next']) == (
        'Driver LowCount HighAll', '2', '4', '4'
    )


def test_session_breadcrumbs() -> None:
    cases = [
        ('Cadet / Cadet Light Practice 2', ['Cadet Light Practice 2'], ['Rowrah</a> / Cadet']),
        ('Practice 2', ['Practice 2'], []),
        ('Senior / Practice 2', ['Senior', 'Practice 2'], []),
    ]
    with app.app.test_request_context():
        for session_name, must_contain, must_omit in cases:
            html = render_template(
                'session.html',
                metadata={
                    'league': 'fat_pro',
                    'class': 'cadet',
                    'date': '2026-05-24',
                    'track': 'Rowrah',
                    'session_name': session_name,
                    'session_id': '09_55_practice_2',
                    'is_final': False,
                },
                drivers=[],
                lap_data={},
                penalties=[],
                overlapping_videos=[],
                prev_session=None,
                next_session=None,
            )
            for snippet in must_contain:
                assert snippet in html
            for snippet in must_omit:
                assert snippet not in html


def test_league_provisional_total_to_count_rendering() -> None:
    championship = {
        'drop_rounds': 2,
        'standings': [
            {
                'name': 'Driver Prov',
                'pos': '1',
                'total_to_count': '155',
                'total_to_count_official': '123',
                'total_all_rounds': '202',
                'total_all_rounds_official': '170',
                'gap_leader': '-',
                'gap_next': '-',
                'drop_rounds': [],
                'rounds': {'R1': {'PF': {'points': '25', 'pos': '1'}}},
            },
            {
                'name': 'Driver Off',
                'pos': '2',
                'total_to_count': '100',
                'total_to_count_official': '100',
                'total_all_rounds': '100',
                'total_all_rounds_official': '100',
                'gap_leader': '55',
                'gap_next': '55',
                'drop_rounds': [],
                'rounds': {'R1': {'PF': {'points': '10', 'pos': '2'}}},
            },
        ],
    }
    with app.app.test_request_context():
        html = render_template(
            'league.html',
            league='fat_pro',
            class_name='cadet',
            meeting_keys=[],
            meetings={},
            years=['2026'],
            selected_year='2026',
            view_mode='date',
            is_kartsim=False,
            track_groups={},
            sorted_track_keys=[],
            meeting_conditions={},
            championship=championship,
        )

    assert '123' in html
    assert 'Including provisional results: 155' in html
    assert '(155)' in html
    assert 'Including provisional results: 100' not in html


def test_aliases_car_and_class_helpers() -> None:
    car_cases = [
        ('25_KSP_e10_mini', 'rotax_e10_mini', 'Rotax E10 Mini', 'cadet'),
        ('25_KSP_Mini_Max', 'rotax_mini_max', 'Rotax Mini Max', 'cadet'),
        ('25_KSP_e10_Bambini', 'rotax_e10_bambino', 'Rotax E10 Bambino', 'bambino'),
        ('25_KSP_e20', 'rotax_e20', 'Rotax E20', None),
        ('25_Ksp_Junior_Max', 'rotax_junior_max', 'Rotax Junior Max', 'junior'),
        ('25_Ksp_Senior_Max', 'rotax_senior_max', 'Rotax Senior Max', None),
        ('25_ksp_Iame_Bambino', 'iame_bambino', 'IAME Bambino', 'bambino'),
        ('KSP_GX200', 'honda_gx200', 'Honda GX200', 'cadet'),
        ('KSP_Iame_Junior_X30', 'x30_junior', 'X30 Junior', 'junior'),
        ('KSP_Iame_Senior_X30', 'x30_senior', 'X30 Senior', None),
        ('Ferrari SF25', 'f1', 'F1', 'f1'),
    ]
    for raw, canonical, display, class_type in car_cases:
        assert aliases.resolve_car_name(raw) == canonical
        assert aliases.get_class_name(canonical) == display
        assert aliases.get_class_info(canonical).class_type == class_type

    class_only_cases = [
        ('sprint_lw', 'Sprint Lightweight', None),
        ('sprint_middleweight', 'Sprint Middleweight', None),
        ('experience_lw', 'Experience Lightweight', None),
        ('experience_junior_lw', 'Experience Junior Lightweight', 'junior'),
        ('experience_junior_slw', 'Experience Junior Super Lightweight', 'junior'),
        ('unknown_cls', 'unknown_cls', None),
    ]
    for class_id, display, class_type in class_only_cases:
        assert aliases.get_class_name(class_id) == display
        assert aliases.get_class_info(class_id).class_type == class_type

    assert aliases.resolve_car_name('  Custom Kart ') == 'custom kart'
    assert aliases.get_consolidated_class('cadet_lw') == 'Cadet'
    assert aliases.get_consolidated_class('cadet_slw') == 'Cadet'
    assert aliases.get_consolidated_class('experience_heavyweight') == 'Experience'
    assert aliases.get_consolidated_class('junior') == 'Junior'
    assert aliases.get_video_source_name('r5') == 'R5'
    assert aliases.get_video_source_name('R5') == 'R5'
    assert aliases.get_video_source_name('unknown') is None


def test_aliases_league_helpers() -> None:
    league_cases = [
        ('fat_us_tx', 'FAT US TX', '#1D4296', 'fat_us', False, 'cadet'),
        ('fat_us_ca', 'FAT US CA', '#1D4296', 'fat_us', False, 'cadet'),
        ('fat_us_mw', 'FAT US MW', '#1D4296', 'fat_us', False, 'cadet'),
        ('fat_de', 'FAT DE', '#1D4296', 'fat_other', False, 'cadet'),
        ('fat_pro', 'FAT Pro', '#1D4296', 'fat', False, 'cadet'),
        ('fat_world_finals', 'FAT World Finals', '#1D4296', 'fat_other', False, 'cadet'),
        ('club100', 'Club 100', '#E31E24', 'club100', False, 'cadet'),
        ('club100_north', 'Club 100 North', '#E31E24', 'club100', False, 'cadet'),
        ('kartsim', 'KartSim', '#3498db', 'sim', True, 'cadet'),
        ('acevo', 'Assetto Corsa Evo', '#e74c3c', 'sim', True, 'f1'),
        ('ac', 'Assetto Corsa', '#e74c3c', 'sim', True, 'f1'),
        ('fekc', 'Forest Edge', '#9b59b6', 'other', False, 'cadet'),
        ('my_custom_league', 'My Custom League', '#94a3b8', 'other', False, 'cadet'),
    ]
    for lg, name, color, group, is_sim, default_cls in league_cases:
        assert aliases.get_league_name(lg) == name
        assert aliases.get_league_color(lg) == color
        assert aliases.get_league_group(lg) == group
        assert aliases.is_sim_league(lg) is is_sim
        assert aliases.get_default_class(lg) == default_cls
    assert aliases.get_default_class(None) == 'cadet'

    group_map = dict(aliases.group_leagues(['fat_us_tx', 'fat_de', 'club100', 'fekc', 'acevo', 'ac']))
    assert group_map == {
        'sim': ['ac', 'acevo'],
        'club100': ['club100'],
        'fat_us': ['fat_us_tx'],
        'fat_other': ['fat_de'],
        'other': ['fekc'],
    }


@pytest.mark.parametrize(
    ('url', 'heroes'),
    [
        ('/league/kartsim/iame_waterswift_restricted_cadet_uk', []),
        ('/league/kartsim/iame_waterswift_restricted_cadet_uk', ['Test Driver']),
        ('/league/kartsim', []),
        ('/track_sessions/kartsim/iame_waterswift_restricted_cadet_uk/Llandow/Dry', []),
    ],
)
def test_kartsim_views_require_hero(url: str, heroes: list[str]) -> None:
    client = app.app.test_client()
    with _patch_kartsim_env(hero_names=heroes):
        resp = client.get(url)
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert 'Driver Selection Required' in html
        if url.startswith('/league/kartsim/') and not heroes:
            assert 'Back to Leagues' in html


def test_kartsim_class_view_condition_pills_link_to_telemetry() -> None:
    client = app.app.test_client()
    df = _kartsim_df([{'Date': '2026-08-29', 'TrackName': 'Clay Pigeon', 'SessionID': '14_59_practice'}])
    meetings = [('iame_waterswift_restricted_cadet_uk', '2026-08-29', 'Clay Pigeon')]
    with _patch_kartsim_env(['Test Driver'], df=df, meetings=meetings, sessions=[_make_session()]):
        resp = client.get('/league/kartsim/iame_waterswift_restricted_cadet_uk')
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        expected_url = (
            '/telemetry/kartsim/iame_waterswift_restricted_cadet_uk'
            '/2026-08-29/Clay%20Pigeon?track_conditions=Dry'
        )
        assert expected_url in html
        assert '/track_sessions/kartsim' not in html


def test_kartsim_class_view_filters_sessions_by_hero_driver() -> None:
    client = app.app.test_client()
    df = _kartsim_df([{
        'Date': '2026-11-10',
        'TrackName': 'Willow Springs Reverse',
        'Name': 'Katia Guseinova',
        'SessionID': '13_00_practice',
    }])
    session = _make_session(
        session_id='13_00_practice',
        session_name='13:00 Practice',
        session_start_datetime='2026-11-10 13:00',
    )
    meetings = [('iame_waterswift_restricted_cadet_uk', '2026-11-10', 'Willow Springs Reverse')]
    with _patch_kartsim_env(
        ['Katia Guseinova'],
        df=df,
        meetings=meetings,
        find_sessions_side_effect=lambda **kw: [session] if 'Katia Guseinova' in (kw.get('driver_names') or []) else [],
    ) as mock_find:
        resp = client.get('/league/kartsim/iame_waterswift_restricted_cadet_uk')
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert '13:00 Practice' in html
        assert '10:00 Practice' not in html
        mock_find.assert_called_with(
            leagues='kartsim',
            classes='iame_waterswift_restricted_cadet_uk',
            date='2026-11-10',
            track='Willow Springs Reverse',
            driver_names=['Katia Guseinova'],
        )


def test_kartsim_league_view_shows_cards_and_by_track_grouping() -> None:
    client = app.app.test_client()
    df = _kartsim_df([
        {'Date': '2026-08-29', 'TrackName': 'Clay Pigeon', 'SessionID': '14_59_practice'},
        {'Class': 'x30_junior', 'Date': '2026-08-30', 'TrackName': 'Whilton Mill', 'SessionID': '15_00_practice'},
    ])
    meetings = [
        ('iame_waterswift_restricted_cadet_uk', '2026-08-29', 'Clay Pigeon'),
        ('x30_junior', '2026-08-30', 'Whilton Mill'),
    ]
    with _patch_kartsim_env(['Test Driver'], df=df, meetings=meetings, sessions=[_make_session()]):
        resp_date = client.get('/league/kartsim')
        assert resp_date.status_code == 200
        html_date = resp_date.get_data(as_text=True)
        for token in (
            'By Date', 'By Track', 'Activity', 'id="class-filter"', 'value="all"',
            'IAME Waterswift Restricted Cadet UK', 'X30 Junior', 'Clay Pigeon', 'Whilton Mill',
        ):
            assert token in html_date

        resp_track = client.get('/league/kartsim?view=by_track')
        assert resp_track.status_code == 200
        html_track = resp_track.get_data(as_text=True)
        for token in (
            'kartsim-track-class-group', 'kartsim-track-class-title',
            'Clay Pigeon', 'Whilton Mill', '1 session',
        ):
            assert token in html_track


def test_kartsim_track_sessions_view_multiple_heroes() -> None:
    client = app.app.test_client()
    df = _kartsim_df([
        {
            'Date': '2026-08-29', 'TrackName': 'Willow Springs Reverse', 'Name': 'Pilot A',
            'SessionID': 's1', 'Lap': 1, 'LapTimeSeconds': 61.2,
        },
        {
            'Date': '2026-09-05', 'TrackName': 'Willow Springs Reverse', 'Name': 'Pilot B',
            'SessionID': 's2', 'Lap': 1, 'LapTimeSeconds': 62.1,
        },
    ])
    sessions = [
        _make_session(session_id='s1', date='2026-08-29'),
        _make_session(session_id='s2', date='2026-09-05'),
    ]
    with _patch_kartsim_env(['Pilot A', 'Pilot B', 'Pilot C'], df=df, sessions=sessions):
        resp = client.get(
            '/track_sessions/kartsim/iame_waterswift_restricted_cadet_uk/Willow%20Springs%20Reverse?year=2026'
        )
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert html.count('class="plot-card"') == 2
        assert 'driver=Pilot+A' in html
        assert 'driver=Pilot+B' in html
        assert 'year=2026' in html
        assert html.index('Pilot A') < html.index('Pilot B')
        assert 'Pilot C' not in html


def test_track_plot_filters_by_driver_param() -> None:
    client = app.app.test_client()
    df = _kartsim_df([
        {
            'Date': '2026-08-29', 'DateTime': '2026-08-29 10:00', 'TrackName': 'Willow Springs Reverse',
            'SessionName': 'Practice', 'Name': 'Pilot A', 'SessionID': 's1',
            'Lap': 1, 'LapTimeSeconds': 61.5, 'Pos': 1,
        },
        {
            'Date': '2026-08-29', 'DateTime': '2026-08-29 10:00', 'TrackName': 'Willow Springs Reverse',
            'SessionName': 'Practice', 'Name': 'Pilot A', 'SessionID': 's1',
            'Lap': 2, 'LapTimeSeconds': 61.1, 'Pos': 1,
        },
    ])
    with (
        patch('plot_handlers.plot_cache.get', return_value=None),
        patch('plot_handlers.plot_cache.set'),
        patch('plot_handlers.db.load', return_value=df) as mock_load,
    ):
        resp = client.get(
            '/track_plot/kartsim/iame_waterswift_restricted_cadet_uk/'
            'Willow%20Springs%20Reverse.png?year=2026&driver=Pilot+A'
        )
        assert resp.status_code == 200
        assert resp.mimetype == 'image/png'
        mock_load.assert_called_once_with(
            leagues='kartsim',
            classes='iame_waterswift_restricted_cadet_uk',
            track='Willow Springs Reverse',
            year='2026',
            track_conditions=None,
            driver_names=('Pilot A',),
        )


@pytest.mark.parametrize(
    ('league', 'cls_name', 'date_str', 'raw_track', 'canonical_track', 'dt_str', 'expected_loc'),
    [
        (
            'kartsim', 'cadet', '2026-09-27', 'Whilton Mill International', 'Whilton Mill',
            '2026-09-27 17:42', '/telemetry/kartsim/cadet/2026-09-27/Whilton%20Mill',
        ),
        ('acevo', 'f1', '2026-10-22', 'Monza', 'Monza', '2026-10-22 00:28', '/telemetry/acevo/f1/2026-10-22/Monza'),
        ('ac', 'f1', '2026-10-22', 'Monza', 'Monza', '2026-10-22 00:28', '/telemetry/ac/f1/2026-10-22/Monza'),
    ],
)
def test_sim_last_meeting_redirect_canonical_track(
    league: str,
    cls_name: str,
    date_str: str,
    raw_track: str,
    canonical_track: str,
    dt_str: str,
    expected_loc: str,
) -> None:
    client = app.app.test_client()
    sess = _make_session(
        session_start_datetime=dt_str,
        class_name=[cls_name],
        date=date_str,
        track_name=raw_track,
    )
    sess_none_dt = _make_session(
        session_start_datetime=cast(Any, None),
        class_name=[cls_name],
        date='2026-01-01',
        track_name='Old Track',
    )
    keys = {'*': {'see_leagues': ['*'], 'see_telemetry': True}}
    with (
        _patch_kartsim_env(['Hero'], sessions=[sess_none_dt, sess], keys=keys),
        patch('app.db.get_track', return_value={'track_name': canonical_track}),
    ):
        resp = client.get(f'/league/{league}/last')
        assert resp.status_code == 302
        assert resp.headers['Location'] == expected_loc


def test_non_sim_last_meeting_redirect() -> None:
    client = app.app.test_client()
    meetings = [
        ('junior', '2026-04-04', 'Shenington'),
        ('cadet', '2026-05-23', 'Rowrah'),
        ('senior', '2026-05-23', 'Rowrah'),
    ]
    with _patch_kartsim_env(
        ['Hero'],
        meetings=meetings,
        find_sessions_side_effect=lambda **kw: [_make_session()] if kw.get('classes') == 'senior' else [],
    ):
        resp_hero = client.get('/league/fat_pro/last')
        assert resp_hero.status_code == 302
        assert resp_hero.headers['Location'] == '/meeting/fat_pro/senior/2026-05-23/Rowrah'

    with _patch_kartsim_env([], meetings=meetings):
        resp_default = client.get('/league/fat_pro/last')
        assert resp_default.status_code == 302
        assert resp_default.headers['Location'] == '/meeting/fat_pro/cadet/2026-05-23/Rowrah'

    with _patch_kartsim_env([], meetings=[]):
        assert client.get('/league/fat_pro/last').status_code == 404


def test_is_safe_url_and_save_settings() -> None:
    with app.app.test_request_context('/', base_url='http://localhost/'):
        assert app._is_safe_url('/league') is True
        assert app._is_safe_url('/settings?tab=1') is True
        assert app._is_safe_url('http://localhost/drivers') is True
        assert app._is_safe_url('') is False
        assert app._is_safe_url(r'/\evil.com') is False
        assert app._is_safe_url(r'\\evil.com') is False
        assert app._is_safe_url('https://evil.com/phish') is False
        assert app._is_safe_url('//evil.com/phish') is False
        assert app._is_safe_url('javascript:alert(1)') is False

    client = app.app.test_client()
    resp_ok = client.post(
        '/save_settings',
        data={
            'hero_pilot': 'Alice, Bob, Alice',
            'disabled_hero': 'Bob, Charlie, Bob',
            'next_url': '/league',
        },
    )
    assert resp_ok.status_code == 302
    assert resp_ok.headers['Location'] == '/league'
    cookies = SimpleCookie()
    for header in resp_ok.headers.getlist('Set-Cookie'):
        cookies.load(header)
    assert cookies['hero_pilot'].value == 'Alice, Bob'
    assert cookies['disabled_heroes'].value == 'Charlie'

    resp_bad_next = client.post(
        '/save_settings',
        data={'hero_pilot': 'Alice', 'next_url': 'https://evil.com/phish'},
    )
    assert resp_bad_next.status_code == 302
    assert resp_bad_next.headers['Location'] == '/settings'

    resp_empty_next = client.post(
        '/save_settings',
        data={'hero_pilot': 'Alice', 'next_url': ''},
    )
    assert resp_empty_next.status_code == 302
    assert resp_empty_next.headers['Location'] == '/settings'


def test_session_view_none_weather_and_driver_view_empty_db() -> None:
    client = app.app.test_client()
    with patch('app.db.load', return_value=pd.DataFrame()):
        assert client.get('/driver/Ghost').status_code == 404

    session_df = pd.DataFrame([{
        'SessionID': 's1',
        'SessionName': 'Practice',
        'Name': 'Driver A',
        'Lap': 1,
        'LapTimeDeleted': False,
        'LapTimeSeconds': 52.345,
        'Pos': 1,
        'PositionsGained': 0,
        'DateTime': '2026-05-24 09:55',
        'TrackName': 'Rowrah',
        'TrackConditions': 'Dry',
        'Temperature': '18C',
        'Weather': None,
        'AlphaTimingURL': '',
    }])
    with (
        patch('app.db.load', return_value=session_df),
        patch('app.db.load_penalties', return_value=pd.DataFrame()),
        patch('app.db.find_sessions', return_value=[]),
    ):
        resp = client.get('/session/fat_pro/cadet/2026-05-24/Rowrah/s1')
        assert resp.status_code == 200


def _extract_hamburger_dropdown(html: str) -> str:
    return html.split('id="navHamburgerDropdown"')[1].split('class="breadcrumb-separator"')[0]


def test_hamburger_menu_active_league_and_class() -> None:
    """Verify the hamburger dropdown includes active league and class links across pages."""
    with app.app.test_request_context():
        root_menu = _extract_hamburger_dropdown(
            render_template('league_list.html', grouped_leagues=[])
        )
        assert 'nav-dropdown-league' not in root_menu
        assert 'nav-dropdown-class' not in root_menu

        league_classes_menu = _extract_hamburger_dropdown(
            render_template('league_classes.html', league='fat_pro', classes=['cadet'])
        )
        assert 'nav-dropdown-league' in league_classes_menu
        assert 'href="/league/fat_pro"' in league_classes_menu
        assert aliases.get_league_name('fat_pro') in league_classes_menu
        assert 'nav-dropdown-class' not in league_classes_menu

        kartsim_all_menu = _extract_hamburger_dropdown(
            render_template(
                'league.html',
                league='kartsim',
                class_name='cadet',
                selected_class=None,
                available_classes=['cadet'],
                years=[],
                selected_year=None,
                view_mode='by_date',
                is_kartsim=True,
                kartsim_meetings=[],
                kartsim_track_groups={},
                meeting_conditions={},
                meeting_sessions={},
                meeting_keys=[],
                meetings={},
                track_groups={},
                sorted_track_keys=[],
                championship=None,
            )
        )
        assert 'nav-dropdown-league' in kartsim_all_menu
        assert 'href="/league/kartsim"' in kartsim_all_menu
        assert aliases.get_league_name('kartsim') in kartsim_all_menu
        assert 'nav-dropdown-class' not in kartsim_all_menu

        kartsim_class_menu = _extract_hamburger_dropdown(
            render_template(
                'league.html',
                league='kartsim',
                class_name='cadet',
                selected_class='cadet',
                available_classes=['cadet'],
                years=[],
                selected_year=None,
                view_mode='by_date',
                is_kartsim=True,
                kartsim_meetings=[],
                kartsim_track_groups={},
                meeting_conditions={},
                meeting_sessions={},
                meeting_keys=[],
                meetings={},
                track_groups={},
                sorted_track_keys=[],
                championship=None,
            )
        )
        assert 'nav-dropdown-league' in kartsim_class_menu
        assert 'nav-dropdown-class' in kartsim_class_menu
        assert 'href="/league/kartsim/cadet"' in kartsim_class_menu
        assert aliases.get_class_info('cadet').name in kartsim_class_menu

        session_menu = _extract_hamburger_dropdown(
            render_template(
                'session.html',
                metadata={
                    'league': 'fat_pro',
                    'class': 'cadet',
                    'date': '2026-05-24',
                    'track': 'Rowrah',
                    'session_name': 'Practice 2',
                    'session_id': '09_55_practice_2',
                    'is_final': False,
                },
                drivers=[],
                lap_data={},
                penalties=[],
                overlapping_videos=[],
                prev_session=None,
                next_session=None,
            )
        )
        assert 'href="/league/fat_pro"' in session_menu
        assert 'href="/league/fat_pro/cadet"' in session_menu

        telemetry_html = render_template(
            'kartsim_meeting.html',
            league='kartsim',
            class_name='cadet',
            date='2026-11-20',
            track='PFI',
            track_conditions=None,
            telemetry_sessions=[],
            selected_session_id='all',
            get_track_points_url='/api/telemetry',
            google_maps_api_key='',
            has_telemetry=True,
            is_report_mode=False,
            report_title=None,
            report_state=None,
            report_name=None,
        )
        telemetry_menu = _extract_hamburger_dropdown(telemetry_html)
        assert 'href="/league/kartsim"' in telemetry_menu
        assert 'href="/league/kartsim/cadet"' in telemetry_menu
        assert 'class="breadcrumb-meeting-title" title="2026-11-20 - PFI"' in telemetry_html

        gallery_league_menu = _extract_hamburger_dropdown(
            render_template(
                'gallery_league.html',
                league='kartsim',
                league_name=aliases.get_league_name('kartsim'),
                meetings=[],
            )
        )
        assert 'href="/league/kartsim"' in gallery_league_menu
        assert 'nav-dropdown-class' not in gallery_league_menu
