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

import base64
from collections.abc import Callable
from dataclasses import dataclass, field
import io
import json
from pathlib import Path
import time
from typing import Any
from urllib.parse import urlsplit
import uuid
import numpy as np
import pandas as pd
import pytest
from mcp.server.fastmcp import Image
from app import app
from mcp_server import image_tools, lap_tools, report_tools, server, session_tools, track_tools
import telemetry_brtc


PNG_MAGIC = b'\x89PNG\r\n\x1a\n'
VALID_REPORT_HEADER = """<!-- {
  "title": "Turn Analysis Test",
  "league": "kartsim",
  "class_name": "cadet",
  "date": "2026-08-21",
  "track": "Clay Pigeon"
} -->
"""


@dataclass
class _FakeSession:
    meeting_dir: str
    session_id: str
    date: str
    track_name: str
    league: str = 'kartsim'
    class_name: list[str] = field(default_factory=lambda: ['cadet'])
    meeting_folder: str = 'meeting'
    short_name: str = 'Practice'
    session_name: str = 'Practice'
    camera_projection: dict[str, Any] | None = None


def _make_lap_csv(
    driver: str,
    laps_spec: list[tuple[int, float]],
    *,
    base_ts: str = '2026-11-16T18:00:00Z',
    speed: float = 20.0,
) -> str:
    """Build a minimal synthetic RaceTools CSV with 3 points per lap across the given durations."""
    lines = [
        'Format,RaceTools CSV',
        f'Driver name,{driver}',
        '',
        'Time,Latitude,Longitude,Record,Lap,Lap Distance (m),Speed',
    ]
    t_cur = 0.0
    rec = 1
    for lap_num, dur in laps_spec:
        for frac, dist in [(0.0, 0.0), (0.5, 100.0), (1.0, 200.0)]:
            ts = pd.Timestamp(base_ts) + pd.Timedelta(seconds=t_cur + dur * frac)
            ts_str = ts.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'
            lines.append(f'{ts_str},52.275,-1.095,{rec},{lap_num},{dist},{speed}')
            rec += 1
        t_cur += dur
    return '\n'.join(lines) + '\n'


def _patch_race_db(
    monkeypatch: pytest.MonkeyPatch,
    sessions: list[_FakeSession],
    track_info: dict[str, Any],
    *,
    drivers_by_sid: Callable[[str], list[str]] | list[str] | None = None,
    official_df: pd.DataFrame | None = None,
    force_valid_laps: bool = False,
) -> None:
    """Patch RaceDB query methods on the shared singleton class for hermetic tests."""
    def _find_sessions(self: object, **kwargs: object) -> list[_FakeSession]:
        sid = kwargs.get('session_id')
        if sid:
            return [s for s in sessions if s.session_id == sid]
        return list(sessions)

    def _get_drivers(self: object, sid: str, mf: str | None = None) -> list[str]:
        if callable(drivers_by_sid):
            return drivers_by_sid(sid)
        if drivers_by_sid is not None:
            return list(drivers_by_sid)
        return []

    monkeypatch.setattr('race_db.RaceDB.find_sessions', _find_sessions)
    monkeypatch.setattr('race_db.RaceDB.get_track', lambda self, track: track_info)
    monkeypatch.setattr('race_db.RaceDB.get_session_drivers', _get_drivers)
    monkeypatch.setattr('race_db.RaceDB.load', lambda self, **kwargs: (
        official_df if official_df is not None else pd.DataFrame()
    ))
    if force_valid_laps:
        monkeypatch.setattr(lap_tools, 'is_lap_valid', lambda dists, turns, length: True)


def _download_npz_unauthenticated(npz_url: str) -> tuple[Any, Any]:
    parsed = urlsplit(npz_url)
    path_and_query = f'{parsed.path}?{parsed.query}' if parsed.query else parsed.path
    client = app.test_client()
    resp = client.get(path_and_query, environ_base={'REMOTE_ADDR': '192.168.1.100'})
    assert resp.status_code == 200
    assert resp.headers.get('Content-Type') == 'application/x-npz'
    assert resp.data[:4] == b'PK\x03\x04'
    npz = np.load(io.BytesIO(resp.data), allow_pickle=False)
    return resp, npz


@pytest.fixture
def reports_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect report storage to a temporary directory."""
    monkeypatch.setattr('mcp_server.report_tools.get_reports_dir', lambda: str(tmp_path))
    return tmp_path


@pytest.mark.anyio
async def test_fastmcp_tool_registration() -> None:
    tools = await server.mcp.list_tools()
    tool_names = {t.name for t in tools}
    expected = {
        'list_sessions',
        'get_track_info',
        'get_telemetry_plot',
        'get_telemetry_data',
        'get_stats',
        'get_aggregates',
        'get_pace_summary',
        'get_trajectory_plot',
        'get_session_consistency_image',
        'save_report',
        'read_report',
        'edit_report',
    }
    assert expected.issubset(tool_names)


def test_list_sessions_live_and_filtering() -> None:
    sessions = json.loads(server.list_sessions())
    assert isinstance(sessions, list)
    if sessions:
        required_keys = {
            'session_id', 'date', 'track', 'league',
            'class_name', 'session_type', 'driver_names', 'telemetry_channels',
        }
        assert required_keys.issubset(sessions[0].keys())
        assert isinstance(sessions[0]['driver_names'], list)
        assert isinstance(sessions[0]['telemetry_channels'], list)

    lydd_sessions = json.loads(server.list_sessions(track='Lydd'))
    assert isinstance(lydd_sessions, list) and len(lydd_sessions) > 0
    for s in lydd_sessions:
        assert 'lydd' in s['track'].lower()


def test_session_discovery_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify GPS channel discovery, exact case-insensitive driver filtering, and camera/aux metadata."""
    tel_dir = tmp_path / 'telemetry'
    tel_dir.mkdir()
    (tel_dir / '10_00_practice_alice.csv').write_text(
        'Format,RaceTools CSV\nDriver name,Alice Smith\n\n'
        'Time,Latitude,Longitude,Altitude,x,z,Record,Lap,Lap Distance (m),Speed\n'
        '1.0,51.0,0.5,10.0,1.0,2.0,1,1,0.0,20.0\n'
    )
    (tel_dir / '10_00_practice_bob.csv').write_text(
        'Format,RaceTools CSV\nDriver name,Bob Jones\n\n'
        'Time,Latitude,Longitude,Record,Lap,Lap Distance (m),Speed,Throttle\n'
        '1.0,51.0,0.5,1,1,0.0,20.0,50.0\n'
    )

    channels_all, drivers_all = session_tools.collect_session_telemetry_channels_and_drivers(
        tel_dir=str(tel_dir), session_id='10_00_practice', drivers=[],
    )
    assert 'Record' not in channels_all and 'Time' not in channels_all
    assert {'Latitude', 'Longitude', 'Altitude', 'x', 'z', 'Speed', 'Throttle'}.issubset(channels_all)
    assert set(drivers_all) == {'Alice Smith', 'Bob Jones'}

    channels_alice, _ = session_tools.collect_session_telemetry_channels_and_drivers(
        tel_dir=str(tel_dir), session_id='10_00_practice', drivers=[], driver_filter='alice smith',
    )
    assert 'Altitude' in channels_alice
    assert 'Throttle' not in channels_alice

    s_match = _FakeSession(
        meeting_dir=str(tmp_path),
        session_id='10_00_practice',
        date='2026-09-01',
        track_name='Lydd',
        camera_projection={'vfov_deg': 60.0, 'resolution_px': [1280, 720]},
    )
    other_dir = tmp_path / 'other_meeting'
    (other_dir / 'telemetry').mkdir(parents=True)
    (other_dir / 'telemetry' / '11_00_race_charlie.csv').write_text(
        'Format,RaceTools CSV\nDriver name,Charlie\n\nTime,Lap,Lap Distance (m),Speed\n1.0,1,0.0,20.0\n'
    )
    s_other = _FakeSession(
        meeting_dir=str(other_dir), session_id='11_00_race', date='2026-09-01', track_name='Lydd',
        league='club100_south',
    )
    _patch_race_db(
        monkeypatch,
        [s_match, s_other],
        {'lap_length': 100.0},
        drivers_by_sid=lambda sid: ['Alice Smith', 'Bob Jones'] if sid == '10_00_practice' else ['Charlie'],
    )

    # Exact case-insensitive match returns s_match with camera_projection; partial name matches nothing
    exact = json.loads(server.list_sessions(driver_name='alice smith'))
    assert [e['session_id'] for e in exact] == ['10_00_practice']
    assert exact[0]['camera_projection'] == {'vfov_deg': 60.0, 'resolution_px': [1280, 720]}
    assert json.loads(server.list_sessions(driver_name='Alice')) == []

    # Request-context ACL filters unauthorized leagues and drivers
    monkeypatch.setattr('auth.get_current_acl', lambda: {
        'see_telemetry': {'leagues': ['kartsim'], 'drivers': ['Alice Smith']},
    })
    with app.test_request_context('/api/mcp', environ_base={'REMOTE_ADDR': '192.168.1.100'}):
        acl_filtered = json.loads(server.list_sessions())
        assert [e['session_id'] for e in acl_filtered] == ['10_00_practice']
        assert acl_filtered[0]['driver_names'] == ['Alice Smith']
        assert 'Throttle' not in acl_filtered[0]['telemetry_channels']

    # Fallback camera_projection resolution from telemetry file metadata when session record lacks it
    s_no_cam = _FakeSession(
        meeting_dir=str(tmp_path), session_id='10_00_practice', date='2026-09-01', track_name='Lydd',
    )
    monkeypatch.setattr('telemetry_store.extract_camera_projection', lambda d, st: (
        {'vfov_deg': 52.0, 'resolution_px': [1920, 1080]} if 'bob' in st else None
    ))
    resolved = session_tools.resolve_session_camera_projection(s_no_cam, str(tel_dir), driver_filter='Bob Jones')
    assert resolved == {'vfov_deg': 52.0, 'resolution_px': [1920, 1080]}


def test_get_track_info(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify live Lydd metadata structure, geometry toggle, apex normalization, and missing track error."""
    info = server.get_track_info('Lydd')
    assert info['track_name'] == 'Lydd'
    assert info['lap_length'] > 0
    assert isinstance(info['sector_end'], list) and len(info['sector_end']) > 0
    assert isinstance(info['turns'], list) and len(info['turns']) > 0
    assert {'turn_end', 'center_line', 'geojson'}.isdisjoint(info.keys())

    t1 = info['turns'][0]
    assert t1['turn_index'] == 0 and t1['name'] == '1'
    assert isinstance(t1['start'], float) and isinstance(t1['end'], float) and isinstance(t1['apex'], list)
    assert t1['start'] < t1['end']
    if len(info['turns']) > 1:
        assert info['turns'][1]['turn_index'] == 1

    info_with_geom = server.get_track_info('Lydd', include_geometry=True)
    assert len(info_with_geom['center_line']) > 0
    assert len(info_with_geom['geojson']) > 0

    with pytest.raises(ValueError, match='Track not found'):
        server.get_track_info('NonExistentTrack12345')

    # Hermetic check: scalar apex normalized to list & alternate geometry keys stripped
    monkeypatch.setattr('race_db.RaceDB.get_track', lambda self, t: {
        'lap_length': 500,
        'sector_end': [250, 500],
        'turns': [{'name': 'Hairpin', 'start': 10, 'apex': 25, 'end': 40}],
        'centerline': [[0, 0]],
        'boundaries': [[1, 1]],
    })
    compact = track_tools.get_track_info_impl('Synthetic', include_geometry=False)
    assert compact['turns'][0]['apex'] == [25.0]
    assert 'centerline' not in compact and 'boundaries' not in compact


def test_lap_analysis_tools_live_smoke() -> None:
    """Verify live get_stats, get_aggregates, get_pace_summary, and consistency image against Lydd."""
    whole = json.loads(server.get_stats(track='Lydd', date='2026-07-12'))
    assert isinstance(whole, list) and len(whole) > 0
    assert {'session_id', 'lap', 'time_s', 'entry_speed_kmh', 'exit_speed_kmh'}.issubset(whole[0].keys())

    per_turn = json.loads(server.get_stats(track='Lydd', date='2026-07-12', turn_index=0))
    assert isinstance(per_turn, list) and len(per_turn) > 0
    assert per_turn[0]['turn_index'] == 0 and isinstance(per_turn[0]['apexes'], list)
    assert {'turn_name', 'time_s'}.issubset(per_turn[0].keys())
    assert json.loads(server.get_stats(track='Lydd', date='2026-07-12', turn_index=-1)) == []
    assert json.loads(server.get_stats(track='Lydd', date='2026-07-12', turn_index=999)) == []

    aggs = server.get_aggregates(track='Lydd', date='2026-07-12')
    assert 'overall' in aggs and 'lap_time_min_s' in aggs['overall']

    pace = server.get_pace_summary(track='Lydd', date='2026-07-12')
    assert set(pace.keys()) == {'fastest_driver', 'drivers', 'comparisons'}
    assert pace['fastest_driver'] in pace['drivers']
    assert pace['comparisons'] == {}
    drv = pace['drivers'][pace['fastest_driver']]
    assert {'actual_best_s', 'theoretical_best_s', 'total_delta_s', 'turns'}.issubset(drv.keys())
    if drv['turns']:
        assert [t['turn_index'] for t in drv['turns']] == list(range(len(drv['turns'])))

    consistency_img = server.get_session_consistency_image(
        session_id='18_54_practice', track='Lydd', date='2026-07-12'
    )
    assert isinstance(consistency_img, Image)
    assert consistency_img.data is not None and consistency_img.data.startswith(PNG_MAGIC)


def test_get_telemetry_plot_and_trajectory_live_and_validation() -> None:
    """Verify live stacked telemetry/trajectory plots and parameter validation errors."""
    tel_img = server.get_telemetry_plot(
        laps=[('2026-07-12', 'Lydd', '18_54_practice', 23), ('2026-07-12', 'Lydd', '18_54_practice', 25)],
        start_m=12.0,
        end_m=120.0,
        channels=['Speed', 'Throttle', 'Brake', 'Steering Angle', 'Delta Time'],
    )
    assert isinstance(tel_img, Image)
    assert tel_img.data is not None and tel_img.data.startswith(PNG_MAGIC)

    for mode in ('lap', 'delta_t'):
        traj_img = server.get_trajectory_plot(
            laps=[('2026-07-12', 'Lydd', '18_54_practice', 23), ('2026-07-12', 'Lydd', '18_54_practice', 15)],
            color_mode=mode,
        )
        assert isinstance(traj_img, Image)
        assert traj_img.data is not None and traj_img.data.startswith(PNG_MAGIC)

    with pytest.raises(ValueError, match='laps parameter cannot be empty'):
        server.get_telemetry_plot(laps=[], start_m=0.0, end_m=100.0, channels=['Speed'])
    with pytest.raises(ValueError, match='channels parameter cannot be empty'):
        server.get_telemetry_plot(
            laps=[('2026-07-12', 'Lydd', '18_54_practice', 23)], start_m=0.0, end_m=100.0, channels=[]
        )
    with pytest.raises(ValueError, match='start_m must be strictly less than end_m'):
        server.get_telemetry_plot(
            laps=[('2026-07-12', 'Lydd', '18_54_practice', 23)], start_m=120.0, end_m=12.0, channels=['Speed']
        )
    with pytest.raises(ValueError, match='Telemetry file not found'):
        server.get_telemetry_plot(
            laps=[('2026-07-12', 'Lydd', 'non_existent_session', 1)], start_m=0.0, end_m=100.0, channels=['Speed']
        )
    with pytest.raises(ValueError, match="Channel 'NonExistentChannel' not found"):
        server.get_telemetry_plot(
            laps=[('2026-07-12', 'Lydd', '18_54_practice', 23)],
            start_m=12.0,
            end_m=120.0,
            channels=['NonExistentChannel'],
        )
    with pytest.raises(ValueError, match='laps parameter cannot be empty'):
        server.get_trajectory_plot(laps=[])


def test_image_helpers_and_trajectory_color_modes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unit-test parse_lap_spec, outlap CSV extraction, interpolation, color math, and trajectory modes."""
    # parse_lap_spec variants and errors
    assert image_tools.parse_lap_spec(('2026-07-12', 'Lydd', 's1', 23)) == ('2026-07-12', 'Lydd', 's1', 23, None)
    assert image_tools.parse_lap_spec(['2026-11-05', 'WM', 's1', 25, ' Coach ']) == (
        '2026-11-05', 'WM', 's1', 25, 'Coach'
    )
    assert image_tools.parse_lap_spec({
        'date': '2026-11-05', 'track': 'WM', 'session_id': 's1', 'lap': 12, 'driver_name': 'Katia'
    }) == ('2026-11-05', 'WM', 's1', 12, 'Katia')
    assert image_tools.parse_lap_spec({
        'date': '2026-11-05', 'track': 'WM', 'session_id': 's1', 'lap_number': 15, 'driver': 'Coach'
    }) == ('2026-11-05', 'WM', 's1', 15, 'Coach')

    with pytest.raises(ValueError, match="missing 'lap'"):
        image_tools.parse_lap_spec({'date': '2026-11-05', 'track': 'Lydd', 'session_id': 's1'})
    with pytest.raises(ValueError, match='missing required key'):
        image_tools.parse_lap_spec({'date': '2026-11-05', 'lap': 5})
    with pytest.raises(ValueError, match='Lap specification must be'):
        image_tools.parse_lap_spec(('only', 'two'))

    # extract_raw_lap_data with outlap (raw lap 1 < 80% track -> flying lap 1 is raw lap 2)
    csv_file = tmp_path / 'outlap_test.csv'
    csv_file.write_text(
        'Format,RaceTools CSV\nDriver name,Alexey\n\n'
        'Time,Latitude,Longitude,Record,Lap,Lap Distance (m),Speed (km/h)\n'
        '2026-09-12T11:02:00.000Z,50.934,0.907,1,1,117.2,30.0\n'
        '2026-09-12T11:02:30.000Z,50.934,0.907,2,1,1040.0,75.0\n'
        '2026-09-12T11:02:40.000Z,50.934,0.907,3,2,0.0,70.0\n'
        '2026-09-12T11:03:28.409Z,50.934,0.907,4,2,1040.0,72.0\n'
    )
    extracted = image_tools.extract_raw_lap_data(str(csv_file), [1], ['Speed (km/h)'])
    assert extracted[1]['dist'] == [0.0, 1040.0]
    assert extracted[1]['Speed (km/h)'] == [70.0, 72.0]

    with pytest.raises(ValueError, match='has no telemetry data'):
        image_tools.extract_raw_lap_data(str(csv_file), [99], ['Speed (km/h)'])

    bad_dist_csv = tmp_path / 'no_dist.csv'
    bad_dist_csv.write_text('Driver name,A\n\nTime,Lap,Speed\n1.0,1,10.0\n')
    with pytest.raises(ValueError, match='Distance column not found'):
        image_tools.extract_raw_lap_data(str(bad_dist_csv), [1], ['Speed'])

    # interpolate_lap_channels converts Speed m/s -> km/h and computes Delta Time
    grid, interp = image_tools.interpolate_lap_channels(
        [1, 2],
        ['Speed', 'Delta Time'],
        {
            1: {'dist': [0.0, 100.0], 'time': [0.0, 5.0], 'Speed': [10.0, 20.0]},
            2: {'dist': [0.0, 100.0], 'time': [0.0, 6.0], 'Speed': [10.0, 15.0]},
        },
        0.0,
        100.0,
    )
    assert len(grid) == 500
    assert interp[1]['Speed'][-1] == pytest.approx(72.0)
    assert np.allclose(interp[1]['Delta Time'], 0.0)
    assert interp[2]['Delta Time'][-1] == pytest.approx(1.0)

    # Pure time-offset, color & Mercator projection helpers
    assert image_tools._parse_time_seconds('2026-09-12T01:02:03.500+02:00') == pytest.approx(3723.5)
    assert image_tools._parse_time_seconds('2026-09-12T00:01:00.000-05:00') == pytest.approx(60.0)
    assert image_tools._interpolate_delta_t_color(0.0)[:3] == pytest.approx((1.0, 1.0, 0.0))
    assert image_tools._interpolate_delta_t_color(-1.0)[:3] == pytest.approx((0.0, 1.0, 0.0))
    assert image_tools._interpolate_delta_t_color(1.0)[:3] == pytest.approx((1.0, 0.0, 0.0))
    assert image_tools._interpolate_speed_color(0.0)[3] == 1.0
    assert image_tools._interpolate_speed_color(1.0)[3] == 1.0
    assert image_tools._get_segment_color('accel', 0.0, -4.0, 0.0, 0.0, 0.0, 100.0, '#fff') == (1.0, 0.0, 0.0, 1.0)
    assert image_tools._get_segment_color('accel', 0.0, 2.5, 0.0, 0.0, 0.0, 100.0, '#fff') == (0.0, 1.0, 0.0, 1.0)
    assert image_tools._get_segment_color('pedals', 0.0, 0.0, 0.0, 100.0, 0.0, 100.0, '#fff') == (1.0, 0.0, 0.0, 1.0)
    assert image_tools._get_segment_color('pedals', 0.0, 0.0, 100.0, 0.0, 0.0, 100.0, '#fff') == (0.0, 1.0, 0.0, 1.0)
    assert image_tools._get_segment_color('pedals', 0.0, 0.0, 0.0, 0.0, 0.0, 100.0, '#fff') == (1.0, 1.0, 1.0, 1.0)
    assert image_tools._get_segment_color('lap', 50.0, 0.0, 0.0, 0.0, 0.0, 100.0, '#123') == '#123'
    mx, my = image_tools._latlon_to_mercator(0.0, 0.0)
    assert mx == pytest.approx(0.0) and abs(my) < 1e-6

    # Hermetic render_trajectory_plot across all color modes (CSV + crop)
    tel_dir = tmp_path / 'telemetry'
    tel_dir.mkdir()
    (tel_dir / 's_traj_alexey.csv').write_text(
        'Format,RaceTools CSV\nDriver name,Alexey\n\n'
        'Time,Latitude,Longitude,Lap,Lap Distance (m),Speed,Throttle,Brake\n'
        '0.0,51.000,0.500,1,0.0,15.0,100.0,0.0\n'
        '2.0,51.001,0.501,1,50.0,12.0,0.0,60.0\n'
        '4.0,51.002,0.502,1,100.0,18.0,100.0,0.0\n'
        '4.0,51.000,0.500,2,0.0,16.0,100.0,0.0\n'
        '6.2,51.001,0.501,2,50.0,13.0,0.0,50.0\n'
        '8.5,51.002,0.502,2,100.0,17.0,100.0,0.0\n'
    )
    sess = _FakeSession(meeting_dir=str(tmp_path), session_id='s_traj', date='2026-09-12', track_name='SynthTrack')
    _patch_race_db(monkeypatch, [sess], {'lap_length': 100.0, 'geojson': {'features': []}})
    for mode in ('lap', 'pedals', 'accel', 'speed', 'delta_t', 'unknown_fallback'):
        b64 = image_tools.render_trajectory_plot(
            [('2026-09-12', 'SynthTrack', 's_traj', 1), ('2026-09-12', 'SynthTrack', 's_traj', 2)],
            start_m=10.0 if mode == 'delta_t' else None,
            end_m=90.0 if mode == 'delta_t' else None,
            color_mode=mode,
        )
        assert base64.b64decode(b64).startswith(PNG_MAGIC)

    # Outlap CSV normalization in render_trajectory_plot (flying lap 1 -> raw lap 2)
    (tel_dir / 's_outlap_alexey.csv').write_text(
        'Format,RaceTools CSV\nDriver name,Alexey\n\n'
        'Time,Latitude,Longitude,Lap,Lap Distance (m),Speed\n'
        '0.0,51.000,0.500,1,0.0,10.0\n'
        '1.0,51.000,0.501,1,15.0,12.0\n'
        '2.0,51.000,0.500,2,0.0,16.0\n'
        '4.0,51.001,0.501,2,50.0,18.0\n'
        '6.0,51.002,0.502,2,100.0,20.0\n'
    )
    sess_outlap = _FakeSession(
        meeting_dir=str(tmp_path), session_id='s_outlap', date='2026-09-12', track_name='SynthTrack'
    )
    _patch_race_db(monkeypatch, [sess, sess_outlap], {'lap_length': 100.0, 'geojson': {'features': []}})
    outlap_b64 = image_tools.render_trajectory_plot([('2026-09-12', 'SynthTrack', 's_outlap', 1)])
    assert base64.b64decode(outlap_b64).startswith(PNG_MAGIC)

    # render_session_consistency_image with rolling avg (>=3 laps) and empty error
    monkeypatch.setattr(lap_tools, '_load_all_telemetry_laps', lambda *a, **kw: [
        {'lap': i, 'time_s': 40.0 + 0.2 * i} for i in range(1, 5)
    ])
    c_b64 = image_tools.render_session_consistency_image('s_traj', 'SynthTrack', '2026-09-12')
    assert base64.b64decode(c_b64).startswith(PNG_MAGIC)

    monkeypatch.setattr(lap_tools, '_load_all_telemetry_laps', lambda *a, **kw: [])
    with pytest.raises(ValueError, match='No laps found'):
        image_tools.render_session_consistency_image('s_traj', 'SynthTrack', '2026-09-12')


def test_multi_driver_lap_selection_and_plots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify full case-insensitive driver matching, partial-match rejection, and plot legend labels."""
    tel_dir = tmp_path / 'telemetry'
    tel_dir.mkdir()
    coach_csv = tel_dir / '18_43_practice_coach.csv'
    coach_csv.write_text(
        'Format,RaceTools CSV\nDriver name,KartSim Coach RS\n\n'
        'Time,Latitude,Longitude,Record,Lap,Lap Distance (m),Speed,Throttle,Brake\n'
        '10.0,52.275,-1.095,1,1,0.0,20.0,100.0,0.0\n'
        '15.0,52.276,-1.094,2,1,100.0,25.0,100.0,0.0\n'
    )
    student_csv = tel_dir / '18_43_practice_katia.csv'
    student_csv.write_text(
        'Format,RaceTools CSV\nDriver name,Katia Guseinova\n\n'
        'Time,Latitude,Longitude,Record,Lap,Lap Distance (m),Speed,Throttle,Brake\n'
        '10.0,52.275,-1.095,1,1,0.0,18.0,80.0,0.0\n'
        '16.0,52.276,-1.094,2,1,100.0,22.0,90.0,10.0\n'
    )

    sess = _FakeSession(
        meeting_dir=str(tmp_path), session_id='18_43_practice', date='2026-11-05', track_name='Whilton Mill'
    )
    _patch_race_db(monkeypatch, [sess], {'lap_length': 100.0})

    assert image_tools.find_telemetry_csv(
        '18_43_practice', 'Whilton Mill', '2026-11-05', driver_name='kartsim coach rs'
    ) == str(coach_csv)
    assert image_tools.find_telemetry_csv(
        '18_43_practice', 'Whilton Mill', '2026-11-05', driver_name='Katia Guseinova'
    ) == str(student_csv)

    with pytest.raises(ValueError, match="Available drivers: \\['KartSim Coach RS', 'Katia Guseinova'\\]"):
        image_tools.find_telemetry_csv('18_43_practice', 'Whilton Mill', '2026-11-05', driver_name='Coach')
    with pytest.raises(ValueError, match='Telemetry file not found'):
        image_tools.find_telemetry_csv('18', 'Whilton Mill', '2026-11-05')

    monkeypatch.setattr('auth.get_current_acl', lambda: {
        'see_telemetry': {'leagues': ['kartsim'], 'drivers': ['Katia Guseinova']},
    })
    with app.test_request_context('/api/mcp', environ_base={'REMOTE_ADDR': '192.168.1.100'}):
        assert image_tools.find_telemetry_csv('18_43_practice', 'Whilton Mill', '2026-11-05') == str(student_csv)
        with pytest.raises(PermissionError, match='restricted'):
            image_tools.find_telemetry_csv(
                '18_43_practice', 'Whilton Mill', '2026-11-05', driver_name='KartSim Coach RS'
            )

    captured_labels: dict[int | str, str] = {}
    orig_render = image_tools.render_stacked_telemetry_plot

    def _spy_render(*args: Any, **kwargs: Any) -> str:
        lbls = kwargs.get('labels')
        if isinstance(lbls, dict):
            captured_labels.update(lbls)
        return orig_render(*args, **kwargs)

    monkeypatch.setattr(image_tools, 'render_stacked_telemetry_plot', _spy_render)

    lap_specs: list[Any] = [
        ('2026-11-05', 'Whilton Mill', '18_43_practice', 1, 'KartSim Coach RS'),
        {'date': '2026-11-05', 'track': 'Whilton Mill', 'session_id': '18_43_practice', 'lap': 1, 'driver': 'Katia Guseinova'},  # noqa: E501
    ]
    tel_img = server.get_telemetry_plot(laps=lap_specs, start_m=0.0, end_m=100.0, channels=['Speed', 'Delta Time'])
    assert isinstance(tel_img, Image) and tel_img.data is not None and tel_img.data.startswith(PNG_MAGIC)
    assert set(captured_labels.values()) == {
        'KartSim Coach RS - Lap 1 (18_43_practice)',
        'Katia Guseinova - Lap 1 (18_43_practice)',
    }

    traj_img = server.get_trajectory_plot(laps=lap_specs, start_m=0.0, end_m=100.0, color_mode='delta_t')
    assert isinstance(traj_img, Image) and traj_img.data is not None and traj_img.data.startswith(PNG_MAGIC)


def test_get_telemetry_data_live_and_validation() -> None:
    """Verify live Lydd npz receipt bounds, download headers, full-session ceiling, and bad inputs."""
    data = server.get_telemetry_data(
        session_id='18_54_practice',
        track='Lydd',
        date='2026-07-12',
        channels=['Speed', 'Throttle'],
        laps=[23],
        start_m=10.0,
        end_m=60.0,
    )
    assert 'data' not in data
    assert data['schema'] == 'brbr.telemetry_npz.v1'
    assert data['format'] == 'npz'
    assert data['expires_in_s'] == 1800
    assert '/api/telemetry/npz?token=' in data['npz_url']
    assert 'brbrtelemetry/1.0' in data['python_load_example']
    assert len(json.dumps(data)) < 4096
    assert data['laps'] == [23] and data['row_count'] > 0
    assert data['columns'] == ['Time', 'Lap', 'Lap Distance', 'Speed', 'Throttle']

    resp, npz = _download_npz_unauthenticated(data['npz_url'])
    assert 'attachment;' in (resp.headers.get('Content-Disposition') or '')
    assert resp.headers.get('ETag')
    assert 'max-age=1800' in (resp.headers.get('Cache-Control') or '')
    meta = json.loads(str(npz['__meta__']))
    assert meta['row_count'] == data['row_count'] and meta['columns'] == data['columns']
    assert npz['Time'].dtype == np.float64 and npz['Lap'].dtype == np.int16
    assert npz['Lap Distance'].dtype == np.float32 and npz['Speed'].dtype == np.float32
    assert len(npz['Time']) == data['row_count']
    assert np.all(npz['Lap'] == 23)
    assert np.all((npz['Lap Distance'] >= 10.0 - 1e-3) & (npz['Lap Distance'] <= 60.0 + 1e-3))

    full_data = server.get_telemetry_data(session_id='18_54_practice', track='Lydd', date='2026-07-12')
    assert 'data' not in full_data and len(json.dumps(full_data)) < 4096
    assert full_data['row_count'] > data['row_count'] and len(full_data['laps']) > 1

    with pytest.raises(ValueError, match='start_m must be strictly less than end_m'):
        server.get_telemetry_data(
            session_id='18_54_practice', track='Lydd', date='2026-07-12', start_m=100.0, end_m=50.0
        )
    with pytest.raises(ValueError, match='laps parameter cannot be empty'):
        server.get_telemetry_data(session_id='18_54_practice', track='Lydd', date='2026-07-12', laps=[])
    with pytest.raises(ValueError, match="Channel 'UnknownChan' not found"):
        server.get_telemetry_data(
            session_id='18_54_practice', track='Lydd', date='2026-07-12', channels=['UnknownChan']
        )


def test_get_telemetry_data_aux_streams_and_dtypes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify high-timestamp float64 precision, BRTC primary + 500 Hz aux streaming, and helper edge cases."""
    tel_dir = tmp_path / 'telemetry'
    tel_dir.mkdir()

    # High session timestamp around t = 60627s where float32 ULP (~7.8ms) would corrupt 100 Hz (10ms) deltas
    n_prim = 26
    prim_ts = 60627.0 + np.arange(n_prim, dtype=np.float64) * 0.04
    prim_lap = np.where(np.arange(n_prim) < 2, np.nan, np.where(prim_ts < 60627.5, 1.0, 2.0))
    prim_dist = np.where(
        prim_ts < 60627.5,
        (prim_ts - 60627.0) * 25.0,
        (prim_ts - 60627.5) * 30.0,
    )
    prim_speed = np.where(np.arange(n_prim) == 1, np.nan, np.where(prim_ts < 60627.5, 25.0, 30.0))
    eeg_col = np.where(np.arange(n_prim) == 2, np.nan, 500.0 + np.arange(n_prim, dtype=np.float64) * 10.0)

    telemetry_brtc.write_brtc(
        str(tel_dir / '18_06_practice_alexey.primary.brtc'),
        columns={
            'Time': prim_ts,
            'Latitude': 34.87123456 + np.arange(n_prim, dtype=np.float64) * 1e-6,
            'Longitude': -118.26456789 - np.arange(n_prim, dtype=np.float64) * 1e-6,
            'Lap': prim_lap,
            'Lap Distance': prim_dist,
            'Speed': prim_speed,
            'x': np.linspace(-15.0, 15.0, n_prim, dtype=np.float64),
            'z': np.linspace(100.0, 130.0, n_prim, dtype=np.float64),
            'EEG': eeg_col,
        },
        metadata={
            'Format': 'RaceTools CSV',
            'Driver name': 'Alexey Guseynov',
            'driver_name': 'Alexey Guseynov',
            'session_start_date': '2026-11-16',
            'aux_streams': ['spikerbit'],
            'camera_projection': {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]},
        },
        preferred_scales={'Time': 1e-4, 'Latitude': 1e-7, 'Longitude': 1e-7, 'Speed': 1e-3, 'EEG': 1.0},
    )

    # 500 Hz auxiliary stream starting 0.2s before primary GPS lock (early rows get Lap == -1)
    aux_ts = np.concatenate([
        np.array([60626.800, 60626.802], dtype=np.float64),
        60627.0 + np.arange(501, dtype=np.float64) * 0.002,
    ])
    telemetry_brtc.write_brtc(
        str(tel_dir / '18_06_practice_alexey.aux.spikerbit.brtc'),
        columns={'Time': aux_ts, 'EEG': np.linspace(400.0, 900.0, aux_ts.size, dtype=np.float64)},
        metadata={'stream_name': 'spikerbit', 'session_start_date': '2026-11-16', 'sample_rate_hz': 500.0},
        preferred_scales={'Time': 1e-4, 'EEG': 1.0},
    )

    sess = _FakeSession(
        meeting_dir=str(tmp_path),
        meeting_folder='2026_11_16_willow',
        session_id='18_06_practice',
        date='2026-11-16',
        track_name='Willow Springs Reverse',
        class_name=['senior'],
        camera_projection={'vfov_deg': 50.0, 'resolution_px': [1920, 1080]},
    )
    _patch_race_db(
        monkeypatch,
        [sess],
        {'lap_length': 15.0, 'sector_end': [15.0], 'turns': []},
        drivers_by_sid=['Alexey Guseynov'],
    )

    listed = json.loads(server.list_sessions(track='Willow Springs Reverse', date='2026-11-16'))
    assert len(listed) == 1
    assert listed[0]['aux_streams']['spikerbit']['channels'] == ['EEG']
    assert listed[0]['aux_streams']['spikerbit']['sample_rate_hz'] == pytest.approx(500.0, rel=0.02)
    assert listed[0]['aux_streams']['spikerbit']['row_count'] == aux_ts.size

    # Primary telemetry download + dtypes + NaN/camera_projection preservation
    prim_res = server.get_telemetry_data(
        session_id='18_06_practice',
        track='Willow Springs Reverse',
        date='2026-11-16',
        channels=['Latitude', 'Longitude', 'Speed', 'x', 'z', 'EEG'],
    )
    assert prim_res['camera_projection'] == {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}
    assert prim_res['dtypes'] == {
        'Time': 'float64', 'Lap': 'int16', 'Latitude': 'float64', 'Longitude': 'float64',
        'default': 'float32', '__meta__': 'str',
    }
    _, npz = _download_npz_unauthenticated(prim_res['npz_url'])
    assert npz['Time'].dtype == np.float64
    assert np.allclose(np.diff(npz['Time'][:4]), 0.04, atol=1e-9)
    assert npz['Latitude'].dtype == np.float64 and npz['Longitude'].dtype == np.float64
    assert np.allclose(np.diff(npz['Latitude'][:4]), 1e-6, atol=2e-7)
    assert npz['Lap'].dtype == np.int16 and npz['Lap'][-1] >= 1
    assert npz['Speed'].dtype == np.float32 and npz['x'].dtype == np.float32
    assert float(npz['Speed'][0]) == pytest.approx(90.0, abs=0.05)  # 25 m/s -> 90 km/h
    assert np.isnan(npz['Speed'][1]) and np.isnan(npz['EEG'][2])
    assert json.loads(str(npz['__meta__']))['camera_projection'] == {'vfov_deg': 50.0, 'resolution_px': [1920, 1080]}

    # Full native-rate 500 Hz aux download verifies pre-GPS Lap == -1 and 2 ms steps
    aux_full = server.get_telemetry_data(
        session_id='18_06_practice', track='Willow Springs Reverse', date='2026-11-16', raw_aux_stream='spikerbit'
    )
    _, aux_npz = _download_npz_unauthenticated(aux_full['npz_url'])
    assert json.loads(str(aux_npz['__meta__']))['raw_aux_stream'] == 'spikerbit'
    assert aux_npz['Time'].dtype == np.float64
    assert np.allclose(np.diff(aux_npz['Time'][2:6]), 0.002, atol=1e-9)
    assert aux_npz['Lap'].dtype == np.int16
    assert aux_npz['Lap'][0] == -1 and aux_npz['Lap'][1] == -1 and aux_npz['Lap'][2] == 0 and aux_npz['Lap'][-1] == 1

    # Distance/lap-filtered 500 Hz aux slice (normalized Lap 1 == raw Lap 2 at 30 m/s -> 3..12m = 0.3s ~150 samples)
    aux_sliced = server.get_telemetry_data(
        session_id='18_06_practice',
        track='Willow Springs Reverse',
        date='2026-11-16',
        laps=[1],
        start_m=3.0,
        end_m=12.0,
        raw_aux_stream='spikerbit',
    )
    assert 145 <= aux_sliced['row_count'] <= 155
    _, aux_slice_npz = _download_npz_unauthenticated(aux_sliced['npz_url'])
    assert np.all(aux_slice_npz['Lap'] == 1)
    assert np.all((aux_slice_npz['Lap Distance'] >= 3.0 - 1e-3) & (aux_slice_npz['Lap Distance'] <= 12.0 + 1e-3))

    with pytest.raises(ValueError, match='spikerbit'):
        server.get_telemetry_data(
            session_id='18_06_practice',
            track='Willow Springs Reverse',
            date='2026-11-16',
            raw_aux_stream='nonexistent_sensor',
        )

    # Direct pack_telemetry_npz & _interpolate_primary_lap_and_dist_to_aux edge cases
    direct = np.load(
        io.BytesIO(session_tools.pack_telemetry_npz(
            {'schema': 'brbr.telemetry_npz.v1', 'row_count': 3},
            {'Time': [60627.0, 60627.01, 60627.02], 'Lap': [None, 1, 2], 'Speed': [None, 50.0, 55.0]},
        )),
        allow_pickle=False,
    )
    assert list(direct['Lap']) == [-1, 1, 2] and np.isnan(direct['Speed'][0])

    out_l, out_d = session_tools._interpolate_primary_lap_and_dist_to_aux(
        np.array([0.0, 1.0]), np.array([]), np.array([]), np.array([])
    )
    assert out_l is not None and out_d is not None and np.all(np.isnan(out_l)) and np.all(np.isnan(out_d))

    # Across lap boundary (d goes 95 -> 0), distance holds d0 rather than linearly blending backward
    b_lap, b_dist = session_tools._interpolate_primary_lap_and_dist_to_aux(
        np.array([1.5, 5.0]),
        np.array([1.0, 2.0]),
        np.array([1.0, 2.0]),
        np.array([95.0, 0.0]),
    )
    assert b_lap is not None and b_dist is not None
    assert b_dist[0] == pytest.approx(95.0) and np.isnan(b_dist[1])


def test_npz_token_security_base_url_and_acl(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify NPZ URL origin resolution, stateless downloads, request ACLs, and deterministic token verification."""
    test_key = 'test-npz-api-key'
    monkeypatch.setattr('auth.load_keys', lambda: {
        test_key: {
            'see_telemetry': {'leagues': ['*'], 'drivers': ['*']},
            'see_leagues': ['*'],
            'see_drivers': True,
        }
    })
    monkeypatch.setenv('BRBRDB_HMAC_SECRET', 'unit-test-hmac-secret-999')
    monkeypatch.setenv('BRBRDB_PUBLIC_BASE_URL', 'https://telemetry.example.org/')

    client = app.test_client()

    def _call_get_telemetry(headers: dict[str, str], req_id: int) -> dict[str, Any]:
        resp = client.post(
            '/api/mcp',
            headers={'X-API-Key': test_key, **headers},
            json={
                'jsonrpc': '2.0',
                'id': req_id,
                'method': 'tools/call',
                'params': {
                    'name': 'get_telemetry_data',
                    'arguments': {'session_id': '18_54_practice', 'track': 'Lydd', 'date': '2026-07-12', 'laps': [23]},
                },
            },
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        )
        assert resp.status_code == 200
        return json.loads(resp.get_json()['result']['content'][0]['text'])

    res_env = _call_get_telemetry(
        {'X-Forwarded-Proto': 'https', 'X-Forwarded-Host': 'ignored.example.org'}, 77
    )
    assert test_key not in res_env['npz_url']
    assert res_env['npz_url'].startswith('https://telemetry.example.org/api/telemetry/npz?token=')

    # Repeatable stateless download without cookies/API key or temp disk cache
    _, npz1 = _download_npz_unauthenticated(res_env['npz_url'])
    _, npz2 = _download_npz_unauthenticated(res_env['npz_url'])
    assert not Path('/tmp/brbrdb_npz_cache').exists()
    assert np.array_equal(npz1['Time'], npz2['Time'])

    monkeypatch.delenv('BRBRDB_PUBLIC_BASE_URL', raising=False)
    res_fwd = _call_get_telemetry(
        {'X-Forwarded-Proto': 'https', 'X-Forwarded-Host': 'proxy.brbrkitten.com'}, 78
    )
    assert res_fwd['npz_url'].startswith('https://proxy.brbrkitten.com/api/telemetry/npz?token=')

    # Request-context ACL enforcement blocks unauthorized callers inside Flask requests
    monkeypatch.setattr('auth.get_current_acl', lambda: {'see_telemetry': False})
    with app.test_request_context('/api/mcp', environ_base={'REMOTE_ADDR': '192.168.1.100'}):
        with pytest.raises(PermissionError, match='Access to the telemetry data is restricted'):
            session_tools.get_telemetry_data_impl(
                session_id='18_54_practice', track='Lydd', date='2026-07-12'
            )

    # Token verification: tamper non-padding sig byte (sig_b64[0]), trailing padding bits, payload, exp, version
    token_str = res_env['npz_url'].split('token=', 1)[1]
    payload_b64, sig_b64 = token_str.split('.', 1)
    tampered_sig = f"{payload_b64}.{('A' if sig_b64[0] != 'A' else 'B') + sig_b64[1:]}"
    tampered_payload = f"{('A' if payload_b64[0] != 'A' else 'B') + payload_b64[1:]}.{sig_b64}"

    # Flip bit 0 of the 43rd base64url char (trailing unused padding bits): decodes identically but is non-canonical
    b64u = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'
    non_canonical_last = b64u[b64u.index(sig_b64[-1]) ^ 1]
    non_canonical_sig = f'{payload_b64}.{sig_b64[:-1]}{non_canonical_last}'
    assert session_tools._b64url_decode(sig_b64) == session_tools._b64url_decode(sig_b64[:-1] + non_canonical_last)

    expired_token, _ = session_tools.create_npz_token(
        {'v': 1, 'sid': '18_54_practice', 'trk': 'Lydd', 'dt': '2026-07-12'},
        ttl_s=1800,
        now=time.time() - 3600.0,
    )
    bad_ver_token, _ = session_tools.create_npz_token({'v': 2, 'sid': '18_54_practice', 'trk': 'Lydd'})

    for bad_token in (tampered_sig, non_canonical_sig, tampered_payload, expired_token, bad_ver_token):
        resp = client.get(
            f'/api/telemetry/npz?token={bad_token}',
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        )
        assert resp.status_code == 403

    # Untrusted X-Forwarded-Proto / X-Forwarded-Host values are rejected by resolve_public_base_url
    with app.test_request_context(
        '/api/mcp',
        headers={
            'Host': 'safe.example.org',
            'X-Forwarded-Proto': 'javascript',
            'X-Forwarded-Host': 'evil.com/phish@attacker',
        },
    ):
        assert session_tools.resolve_public_base_url() == 'http://safe.example.org'

    for malformed in ('', 'nodot', 'abc.', '.def', '@@@.@@@'):
        with pytest.raises(PermissionError):
            session_tools.verify_npz_token(malformed)


def test_save_and_read_report_lifecycle(reports_dir: Path) -> None:
    """Verify UUID report creation/overwrite, metadata validation, line-sliced reads, and traversal blocks."""
    content = f'{VALID_REPORT_HEADER}Line 1\nLine 2\nLine 3\n'
    res = server.save_report(content=content)
    report_id = res['report_id']
    assert res['status'] == 'success'
    assert str(uuid.UUID(report_id)) == report_id
    assert res['filename'] == f'{report_id}.html'
    assert res['url'] == f'https://brbrdb.brbrkitten.com/telemetry/report/{report_id}'
    assert (reports_dir / f'{report_id}.html').read_text() == content

    assert report_tools.validate_uuid(f' {report_id}.html ') == report_id
    assert server.read_report(report_id) == content
    assert 'Turn Analysis Test' in server.read_report(report_id, start_line=1, end_line=2)
    assert server.read_report(report_id, start_line=100, end_line=105) == ''

    with pytest.raises(ValueError, match='metadata could not be parsed'):
        server.save_report(content='<div>No metadata</div>')
    with pytest.raises(ValueError, match='missing required field'):
        server.save_report(content='<!-- {"title": "Only Title"} -->\n<div>Body</div>')
    with pytest.raises(ValueError, match='cannot be empty'):
        server.edit_report(report_id=report_id, target_content='', replacement_content='x')
    with pytest.raises(ValueError, match='must be a valid UUID'):
        server.save_report(content=f'{VALID_REPORT_HEADER}<div>Test</div>', report_id='my_cool_report')

    for bad_path in ('../secret', 'subdir/report', 'subdir\\report'):
        with pytest.raises(ValueError, match='path traversal'):
            server.read_report(bad_path)

    with pytest.raises(FileNotFoundError, match='not found'):
        server.read_report(str(uuid.uuid4()))


def test_edit_report_surgical_and_errors(reports_dir: Path) -> None:
    """Verify full/line-scoped edits, allow_multiple handling, and metadata integrity guards."""
    content = f'{VALID_REPORT_HEADER}Line 1\nTarget line\nRepeat token\nRepeat token\nLine 5\n'
    report_id = server.save_report(content=content)['report_id']

    msg = server.edit_report(report_id=report_id, target_content='Target line', replacement_content='Replaced line')
    assert 'updated successfully (1 replacement)' in msg
    assert 'Replaced line' in server.read_report(report_id)

    with pytest.raises(ValueError, match='Target content found 2 times'):
        server.edit_report(report_id=report_id, target_content='Repeat token', replacement_content='Once')

    msg_multi = server.edit_report(
        report_id=report_id,
        target_content='Repeat token',
        replacement_content='Scoped',
        start_line=9,
        end_line=11,
        allow_multiple=True,
    )
    assert '2 replacements' in msg_multi
    assert server.read_report(report_id).count('Scoped') == 2

    with pytest.raises(ValueError, match='cannot be empty'):
        server.edit_report(report_id=report_id, target_content='', replacement_content='x')
    with pytest.raises(ValueError, match='must be a valid UUID'):
        server.edit_report(report_id='bad_name', target_content='a', replacement_content='b')
    with pytest.raises(FileNotFoundError, match='not found'):
        server.edit_report(report_id=str(uuid.uuid4()), target_content='a', replacement_content='b')
    with pytest.raises(ValueError, match='Target content not found'):
        server.edit_report(report_id=report_id, target_content='nonexistent', replacement_content='x')
    with pytest.raises(ValueError, match='missing required field'):
        server.edit_report(report_id=report_id, target_content='"Clay Pigeon"', replacement_content='""')


def test_report_permissions_and_authorship(reports_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify report authorship isolation, localhost admin override, and manage_reports ACL guidance."""
    monkeypatch.setattr('auth.get_current_author', lambda: ('user-a-key', 'User A'))
    report_id = server.save_report(content=f'{VALID_REPORT_HEADER}<div>Author A Report</div>')['report_id']
    server.edit_report(report_id=report_id, target_content='Author A Report', replacement_content='Author A (v2)')

    monkeypatch.setattr('auth.get_current_author', lambda: ('user-b-key', 'User B'))
    with pytest.raises(PermissionError, match='only the report author can edit'):
        server.edit_report(report_id=report_id, target_content='Author A (v2)', replacement_content='Hijacked')
    with pytest.raises(PermissionError, match='only the report author can edit'):
        server.save_report(content=f'{VALID_REPORT_HEADER}<div>Overwritten</div>', report_id=report_id)

    untracked_id = str(uuid.uuid4())
    (reports_dir / f'{untracked_id}.html').write_text(f'{VALID_REPORT_HEADER}<div>Untracked</div>')
    with pytest.raises(PermissionError, match='only the report author can edit'):
        server.edit_report(report_id=untracked_id, target_content='Untracked', replacement_content='Hijacked')

    monkeypatch.setattr('auth.load_keys', lambda: {
        'admin-key': {'is_admin': True, 'manage_reports': True},
    })
    monkeypatch.setattr('auth.get_current_author', lambda: ('admin-key', 'Admin'))
    server.edit_report(report_id=report_id, target_content='Author A (v2)', replacement_content='Admin Key Edit')
    assert 'Admin Key Edit' in server.read_report(report_id)

    monkeypatch.setattr('auth.get_current_author', lambda: ('localhost', 'Localhost'))
    server.edit_report(report_id=report_id, target_content='Admin Key Edit', replacement_content='Admin Edit')
    assert 'Admin Edit' in server.read_report(report_id)

    monkeypatch.setattr('mcp_server.report_tools.has_request_context', lambda: True)
    monkeypatch.setattr('auth.get_current_acl', lambda: {'permissions': [], 'see_telemetry': {'leagues': ['other']}})
    with pytest.raises(PermissionError, match='restricted'):
        server.read_report(report_id)
    with pytest.raises(PermissionError, match='does not have permission to manage reports') as exc_info:
        server.save_report(content=f'{VALID_REPORT_HEADER}<div>Denied Report</div>')
    assert 'Guidance for agent:' in str(exc_info.value) and 'Antigravity UI' in str(exc_info.value)


def test_stats_aggregates_and_pace_unit_behaviors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify NaN isolation, canonical turn names, percentile filtering, outlier trimming, and error paths."""
    # Empty laps handling
    monkeypatch.setattr(lap_tools, '_load_all_telemetry_laps', lambda *a, **kw: [])
    empty_agg = server.get_aggregates(track='TestTrack', date='2026-11-16')
    assert empty_agg['lap_count'] == 0 and empty_agg['overall']['lap_time_min_s'] == 0.0
    with pytest.raises(ValueError, match='No valid telemetry data found'):
        server.get_pace_summary(track='TestTrack', date='2026-11-16')

    turns_def = [
        {'name': 'Turn 1', 'start': 10.0, 'end': 40.0, 'apex': [25.0]},
        {'name': 'Priory', 'start': 50.0, 'end': 90.0, 'apex': [70.0]},
        {'name': '1', 'start': 100.0, 'end': 140.0, 'apex': [120.0]},
        {'name': '', 'start': 150.0, 'end': 190.0, 'apex': [170.0]},
    ]
    laps_fixture = [
        {
            'session_id': '12_34_qualifying',
            'lap_id_stem': '12_34_qualifying_driver_a',
            'date': '2026-11-21',
            'driver_name': 'Driver A',
            'lap': 1,
            'time_s': 40.0,
            'points': [
                {'dist': 0.0, 'time': 0.0, 'speed': 60.0, 'steering': 2.0},
                {'dist': 10.0, 'time': 0.5, 'speed': None, 'steering': -15.0},
                {'dist': 25.0, 'time': 1.5, 'speed': 35.0, 'steering': -24.5},
                {'dist': 40.0, 'time': 2.5, 'speed': None, 'steering': 5.0},
                {'dist': 70.0, 'time': 4.0, 'speed': 42.0, 'steering': -15.0},
                {'dist': 120.0, 'time': 7.0, 'speed': 50.0, 'steering': 12.0},
                {'dist': 170.0, 'time': 10.0, 'speed': 48.0, 'steering': -10.0},
                {'dist': 200.0, 'time': 12.0, 'speed': 65.0, 'steering': 0.0},
            ],
            'sector_times': [40.0],
            'turn_times': [2.0, 3.0, 2.8, 3.1],
            'turns_def': turns_def,
        },
        {
            'session_id': '12_34_qualifying',
            'lap_id_stem': '12_34_qualifying_driver_a',
            'date': '2026-11-21',
            'driver_name': 'Driver A',
            'lap': 2,
            'time_s': 51.0,
            'points': [
                {'dist': 0.0, 'time': 0.0, 'speed': None, 'steering': None},
                {'dist': 25.0, 'time': 1.5, 'speed': None, 'steering': None},
                {'dist': 200.0, 'time': 3.5, 'speed': None, 'steering': None},
            ],
            'sector_times': [51.0],
            'turn_times': [2.5, 3.5, 3.0, 3.5],
            'turns_def': turns_def,
        },
    ]
    monkeypatch.setattr(lap_tools, '_load_all_telemetry_laps', lambda *a, **kw: list(laps_fixture))

    def _reject_nonfinite(const: str) -> None:
        raise ValueError(f'Non-standard JSON constant: {const}')

    stats = json.loads(server.get_stats(track='Silverstone', turn_index=0), parse_constant=_reject_nonfinite)
    assert len(stats) == 2
    assert stats[0]['turn_name'] == 'Turn 1'
    assert stats[0]['entry_speed_kmh'] == 50.0 and stats[0]['exit_speed_kmh'] == 37.3
    assert stats[0]['apexes'][0]['min_speed_kmh'] == 35.0
    assert stats[0]['apexes'][0]['max_steering_deg'] == 24.5
    assert stats[1]['entry_speed_kmh'] is None and stats[1]['apexes'][0]['min_speed_kmh'] is None

    priory_stats = json.loads(server.get_stats(track='Silverstone', turn_index=1))
    unnamed_stats = json.loads(server.get_stats(track='Silverstone', turn_index=3))
    assert priory_stats[0]['turn_name'] == 'Priory' and unnamed_stats[0]['turn_name'] == 'Turn 4'

    aggs = json.loads(json.dumps(server.get_aggregates(track='Silverstone'), allow_nan=False), parse_constant=_reject_nonfinite)  # noqa: E501
    for expected_key in ('Turn 1', 'Priory', '1', 'Turn 4'):
        assert expected_key in aggs
    assert 'Turn Priory' not in aggs
    assert aggs['Turn 1']['min_speed_avg_kmh'] == 35.0 and aggs['Turn 1']['max_steering_avg_deg'] == 24.5

    pace = server.get_pace_summary(track='Silverstone', date='2026-11-21')
    pace_drv = pace['drivers']['Driver A']
    assert [t['turn_index'] for t in pace_drv['turns']] == [0, 1, 2, 3]
    assert [t['name'] for t in pace_drv['turns']] == ['Turn 1', 'Priory', '1', 'Turn 4']

    # _extract_turn_speed_metrics ignores NaN boundary samples rather than poisoning deltas
    vmin, entry_sp, exit_sp = lap_tools._extract_turn_speed_metrics(laps_fixture[0], 0)
    assert vmin == 35.0 and entry_sp == pytest.approx(50.0) and exit_sp == pytest.approx(37.333, abs=0.01)

    # Percentile band & single-load exclude_outlier_pct trimming over 5 laps (outliers have distinct speeds)
    five_laps = [
        {
            'session_id': 's1', 'date': '2026-11-21', 'driver_name': 'Driver A', 'lap': i + 1,
            'time_s': t, 'points': [
                {'dist': 0.0, 'time': 0.0, 'speed': sp, 'steering': 0.0},
                {'dist': 25.0, 'time': t / 2, 'speed': sp, 'steering': 0.0},
                {'dist': 50.0, 'time': t, 'speed': sp, 'steering': 0.0},
            ],
            'sector_times': [t], 'turn_times': [t], 'turns_def': turns_def[:1],
        }
        for i, (t, sp) in enumerate([(100.0, 111.0), (20.0, 50.0), (10.0, 999.0), (40.0, 50.0), (30.0, 50.0)])
    ]
    load_calls = 0

    def _counting_loader(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        nonlocal load_calls
        load_calls += 1
        return list(five_laps)

    monkeypatch.setattr(lap_tools, '_load_all_telemetry_laps', _counting_loader)
    med_stats = json.loads(
        server.get_stats(track='Silverstone', percentile_center=50.0, percentile_half_width=10.0)
    )
    assert [s['time_s'] for s in med_stats] == [30.0]

    load_calls = 0
    trimmed_agg = server.get_aggregates(track='Silverstone', exclude_outlier_pct=20.0)
    assert load_calls == 1
    assert trimmed_agg['lap_count'] == 3
    assert trimmed_agg['overall']['lap_time_min_s'] == 20.0
    assert trimmed_agg['overall']['lap_time_max_s'] == 40.0
    assert trimmed_agg['Turn 1']['min_speed_avg_kmh'] == 50.0

    with pytest.raises(ValueError, match='reference_lap=99 not found'):
        server.get_pace_summary(track='Silverstone', date='2026-11-21', reference_driver_name='Driver A', reference_lap=99)  # noqa: E501

    def _loader_ref_missing(track: str, date: str | None = None, sid: str | None = None, drv: str | None = None) -> list[dict[str, Any]]:  # noqa: E501
        return [] if drv == 'Missing Ref' else list(five_laps)

    monkeypatch.setattr(lap_tools, '_load_all_telemetry_laps', _loader_ref_missing)
    with pytest.raises(ValueError, match='reference_driver_name'):
        server.get_pace_summary(track='Silverstone', date='2026-11-21', reference_driver_name='Missing Ref')


def test_get_pace_summary_multi_driver_and_reference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify multi-driver comparisons, case-insensitive full matching, reference_lap, and uniform shape."""
    tel_dir = tmp_path / 'telemetry'
    tel_dir.mkdir()
    (tel_dir / '18_43_practice_coach.csv').write_text(
        'Format,RaceTools CSV\nDriver name,KartSim Coach RS\n\n'
        'Time,Latitude,Longitude,Record,Lap,Lap Distance (m),Speed\n'
        '2026-11-05T18:43:00.000Z,52.275,-1.095,1,1,0.0,22.0\n'
        '2026-11-05T18:43:02.500Z,52.275,-1.095,2,1,50.0,18.0\n'
        '2026-11-05T18:43:05.000Z,52.275,-1.095,3,1,100.0,24.0\n'
        '2026-11-05T18:43:10.000Z,52.275,-1.095,4,1,200.0,25.0\n'
        '2026-11-05T18:43:10.000Z,52.275,-1.095,5,2,0.0,22.0\n'
        '2026-11-05T18:43:12.400Z,52.275,-1.095,6,2,50.0,19.0\n'
        '2026-11-05T18:43:14.800Z,52.275,-1.095,7,2,100.0,24.5\n'
        '2026-11-05T18:43:19.500Z,52.275,-1.095,8,2,200.0,25.5\n'
    )
    (tel_dir / '18_43_practice_katia.csv').write_text(
        'Format,RaceTools CSV\nDriver name,Katia Guseinova\n\n'
        'Time,Latitude,Longitude,Record,Lap,Lap Distance (m),Speed\n'
        '2026-11-05T18:43:00.000Z,52.275,-1.095,1,1,0.0,20.0\n'
        '2026-11-05T18:43:02.800Z,52.275,-1.095,2,1,50.0,15.0\n'
        '2026-11-05T18:43:05.600Z,52.275,-1.095,3,1,100.0,21.0\n'
        '2026-11-05T18:43:11.200Z,52.275,-1.095,4,1,200.0,23.0\n'
        '2026-11-05T18:43:11.200Z,52.275,-1.095,5,2,0.0,20.5\n'
        '2026-11-05T18:43:13.900Z,52.275,-1.095,6,2,50.0,15.5\n'
        '2026-11-05T18:43:16.600Z,52.275,-1.095,7,2,100.0,21.5\n'
        '2026-11-05T18:43:22.000Z,52.275,-1.095,8,2,200.0,23.5\n'
    )

    sess = _FakeSession(
        meeting_dir=str(tmp_path), meeting_folder='2026-11-05_whilton', session_id='18_43_practice',
        date='2026-11-05', track_name='Whilton Mill',
    )
    track_info = {
        'lap_length': 200.0,
        'sector_end': [100.0, 200.0],
        'turns': [
            {'name': 'Christmas', 'start': 0.0, 'apex': [50.0], 'end': 100.0},
            {'name': 'The Boot', 'start': 100.0, 'apex': [150.0], 'end': 200.0},
        ],
    }
    _patch_race_db(
        monkeypatch, [sess], track_info, drivers_by_sid=['KartSim Coach RS', 'Katia Guseinova'], force_valid_laps=True
    )

    cross = server.get_pace_summary(
        track='Whilton Mill', date='2026-11-05', session_id='18_43_practice',
        driver_name='katia guseinova', reference_driver_name='kartsim coach rs',
    )
    assert set(cross.keys()) == {'fastest_driver', 'drivers', 'comparisons'}
    assert cross['fastest_driver'] == 'Katia Guseinova'
    assert cross['drivers']['Katia Guseinova']['actual_best_session'] == '18_43_practice_katia_guseinova'
    assert [t['name'] for t in cross['drivers']['Katia Guseinova']['turns']] == ['Christmas', 'The Boot']
    comp = cross['comparisons']['Katia Guseinova']
    assert comp['driver_best_lap']['lap_number'] == 2
    assert comp['driver_best_lap']['lap_time_s'] == pytest.approx(10.8, abs=0.01)
    assert comp['reference_best_lap']['lap_number'] == 2
    assert comp['reference_best_lap']['lap_time_s'] == pytest.approx(9.5, abs=0.01)
    assert comp['total_best_lap_gap_s'] == pytest.approx(1.3, abs=0.01)
    for tc in comp['turn_comparison']:
        assert tc['best_lap_delta_s'] > 0 and tc['median_delta_s'] > 0 and tc['vmin_delta_kmh'] < 0

    with pytest.raises(ValueError, match='No valid telemetry data found'):
        server.get_pace_summary(track='Whilton Mill', date='2026-11-05', session_id='18_43_practice', driver_name='Katia')  # noqa: E501

    cross_lap1 = server.get_pace_summary(
        track='Whilton Mill', date='2026-11-05', session_id='18_43_practice',
        driver_name='Katia Guseinova', reference_driver_name='KartSim Coach RS', reference_lap=1,
    )
    assert cross_lap1['comparisons']['Katia Guseinova']['reference_best_lap']['lap_number'] == 1
    assert cross_lap1['comparisons']['Katia Guseinova']['reference_best_lap']['lap_time_s'] == pytest.approx(10.0, abs=0.01)  # noqa: E501

    multi = server.get_pace_summary(track='Whilton Mill', date='2026-11-05', session_id='18_43_practice')
    assert multi['fastest_driver'] == 'KartSim Coach RS'
    assert list(multi['drivers'].keys()) == ['KartSim Coach RS', 'Katia Guseinova']
    assert list(multi['comparisons'].keys()) == ['Katia Guseinova']
    assert multi['comparisons']['Katia Guseinova']['total_best_lap_gap_s'] == pytest.approx(1.3, abs=0.01)

    all_vs_ref = server.get_pace_summary(
        track='Whilton Mill', date='2026-11-05', session_id='18_43_practice', reference_driver_name='KartSim Coach RS'
    )
    assert list(all_vs_ref['comparisons'].keys()) == ['Katia Guseinova']

    with pytest.raises(ValueError, match='Multiple drivers found'):
        server.get_pace_summary(track='Whilton Mill', date='2026-11-05', session_id='18_43_practice', reference_lap=1)


def test_get_pace_summary_day_wide_and_separate_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify day-wide official lap matching and multi-driver comparisons across separate sessions."""
    tel_dir = tmp_path / 'telemetry'
    tel_dir.mkdir()
    track_info = {
        'lap_length': 200.0,
        'sector_end': [100.0, 200.0],
        'turns': [
            {'name': 'Turn 1', 'start': 0.0, 'apex': [50.0], 'end': 100.0},
            {'name': 'Turn 2', 'start': 100.0, 'apex': [150.0], 'end': 200.0},
        ],
    }

    # Sub-case A: same driver across 2 sessions with different official lap offsets
    (tel_dir / '17_00_practice_driver_a.csv').write_text(_make_lap_csv('Driver A', [(1, 11.0), (2, 11.2), (3, 11.4)]))
    (tel_dir / '18_06_practice_driver_a.csv').write_text(_make_lap_csv('Driver A', [(1, 12.0), (2, 10.0), (3, 9.5)]))
    sessions_a = [
        _FakeSession(
            meeting_dir=str(tmp_path), meeting_folder='2026-11-16_willow',
            session_id='17_00_practice', date='2026-11-16', track_name='Willow Springs Reverse', class_name=['ka100'],
        ),
        _FakeSession(
            meeting_dir=str(tmp_path), meeting_folder='2026-11-16_willow',
            session_id='18_06_practice', date='2026-11-16', track_name='Willow Springs Reverse', class_name=['ka100'],
        ),
    ]
    df_official = pd.DataFrame([
        {'SessionID': '17_00_practice', 'Name': 'Driver A', 'Lap': 1, 'LapTimeSeconds': 11.02, 'LapTime': '11.020', 'LapTimeDeleted': False},  # noqa: E501
        {'SessionID': '17_00_practice', 'Name': 'Driver A', 'Lap': 2, 'LapTimeSeconds': 11.22, 'LapTime': '11.220', 'LapTimeDeleted': False},  # noqa: E501
        {'SessionID': '17_00_practice', 'Name': 'Driver A', 'Lap': 3, 'LapTimeSeconds': 11.42, 'LapTime': '11.420', 'LapTimeDeleted': False},  # noqa: E501
        {'SessionID': '18_06_practice', 'Name': 'Driver A', 'Lap': 2, 'LapTimeSeconds': 12.01, 'LapTime': '12.010', 'LapTimeDeleted': False},  # noqa: E501
        {'SessionID': '18_06_practice', 'Name': 'Driver A', 'Lap': 3, 'LapTimeSeconds': 10.01, 'LapTime': '10.010', 'LapTimeDeleted': False},  # noqa: E501
        {'SessionID': '18_06_practice', 'Name': 'Driver A', 'Lap': 4, 'LapTimeSeconds': 9.51, 'LapTime': '9.510', 'LapTimeDeleted': False},  # noqa: E501
    ])
    _patch_race_db(
        monkeypatch, sessions_a, track_info, drivers_by_sid=['Driver A'], official_df=df_official, force_valid_laps=True
    )

    single = server.get_pace_summary(
        track='Willow Springs Reverse', date='2026-11-16', session_id='18_06_practice', driver_name='Driver A'
    )
    day_wide = server.get_pace_summary(
        track='Willow Springs Reverse', date='2026-11-16', session_id=None, driver_name='Driver A'
    )
    s_drv, d_drv = single['drivers']['Driver A'], day_wide['drivers']['Driver A']
    assert s_drv['actual_best_lap'] == 4 and s_drv['actual_best_s'] == pytest.approx(9.51, abs=0.001)
    assert d_drv['actual_best_lap'] == 4 and d_drv['actual_best_s'] == pytest.approx(9.51, abs=0.001)
    assert d_drv['actual_best_session'] == '18_06_practice'
    assert [t['best_session'] for t in d_drv['turns']] == ['18_06_practice', '18_06_practice']

    # Sub-case B: two different drivers in separate single-driver sessions
    sep_dir = tmp_path / 'sep' / 'telemetry'
    sep_dir.mkdir(parents=True)
    (sep_dir / '16_00_practice_katia_guseinova.csv').write_text(
        _make_lap_csv('Katia Guseinova', [(1, 10.2), (2, 9.5)], base_ts='2026-11-25T16:00:00Z', speed=22.0)
    )
    (sep_dir / '17_00_practice_alexey_guseynov.csv').write_text(
        _make_lap_csv('Alexey Guseynov', [(1, 11.4), (2, 10.8)], base_ts='2026-11-25T16:00:00Z', speed=22.0)
    )
    sessions_b = [
        _FakeSession(
            meeting_dir=str(tmp_path / 'sep'), meeting_folder='2026-11-25_willow',
            session_id='16_00_practice', date='2026-11-25', track_name='Willow Springs Reverse', class_name=['ka100'],
        ),
        _FakeSession(
            meeting_dir=str(tmp_path / 'sep'), meeting_folder='2026-11-25_willow',
            session_id='17_00_practice', date='2026-11-25', track_name='Willow Springs Reverse', class_name=['ka100'],
        ),
    ]
    _patch_race_db(
        monkeypatch,
        sessions_b,
        track_info,
        drivers_by_sid=lambda sid: ['Katia Guseinova'] if sid == '16_00_practice' else ['Alexey Guseynov'],
        force_valid_laps=True,
    )

    res = server.get_pace_summary(track='Willow Springs Reverse', date='2026-11-25')
    assert set(res.keys()) == {'fastest_driver', 'drivers', 'comparisons'}
    assert 'driver_name' not in res and res['fastest_driver'] == 'Katia Guseinova'
    assert res['drivers']['Katia Guseinova']['actual_best_session'] == '16_00_practice'
    assert res['drivers']['Alexey Guseynov']['actual_best_session'] == '17_00_practice'
    assert res['comparisons']['Alexey Guseynov']['reference_driver_name'] == 'Katia Guseinova'


def test_long_pit_wait_lap_and_canonical_session_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify pit-wait >10x median laps are filtered out and get_stats emits canonical session_id."""
    tel_dir = tmp_path / 'telemetry'
    tel_dir.mkdir()
    (tel_dir / '18_43_practice_alexey_guseynov.csv').write_text(
        'Format,RaceTools CSV\nDriver name,Alexey Guseynov\n\n'
        'Time,Latitude,Longitude,Record,Lap,Lap Distance (m),Speed,Steering Angle\n'
        '2026-11-05T18:43:00.000Z,52.275,-1.095,1,1,0.0,20.0,0.0\n'
        '2026-11-05T18:43:05.000Z,52.275,-1.095,2,1,50.0,15.0,-10.0\n'
        '2026-11-05T18:43:10.000Z,52.275,-1.095,3,1,200.0,22.0,0.0\n'
        '2026-11-05T18:43:10.000Z,52.275,-1.095,4,2,0.0,20.0,0.0\n'
        '2026-11-05T18:43:15.000Z,52.275,-1.095,5,2,50.0,14.0,-12.0\n'
        '2026-11-05T18:43:21.000Z,52.275,-1.095,6,2,200.0,22.0,0.0\n'
        '2026-11-05T18:43:21.000Z,52.275,-1.095,7,3,0.0,20.0,0.0\n'
        '2026-11-05T18:51:41.000Z,52.275,-1.095,8,3,200.0,22.0,0.0\n'
    )

    sess = _FakeSession(
        meeting_dir=str(tmp_path), meeting_folder='2026-11-05_whilton', session_id='18_43_practice',
        date='2026-11-05', track_name='Whilton Mill',
    )
    track_info = {
        'lap_length': 200.0,
        'sector_end': [100.0, 200.0],
        'turns': [
            {'name': 'Christmas', 'start': 10.0, 'apex': [50.0], 'end': 100.0},
            {'name': 'The Boot', 'start': 120.0, 'apex': [150.0], 'end': 190.0},
        ],
    }
    _patch_race_db(
        monkeypatch, [sess], track_info, drivers_by_sid=['Alexey Guseynov'], force_valid_laps=True
    )

    whole = json.loads(server.get_stats(track='Whilton Mill', date='2026-11-05', session_id='18_43_practice'))
    assert [s['lap'] for s in whole] == [1, 2]
    assert whole[0]['session_id'] == '18_43_practice'

    per_turn = json.loads(
        server.get_stats(track='Whilton Mill', date='2026-11-05', session_id='18_43_practice', turn_index=0)
    )
    assert len(per_turn) == 2
    assert per_turn[0]['session_id'] == '18_43_practice'
    assert per_turn[0]['turn_index'] == 0 and per_turn[0]['turn_name'] == 'Christmas'

    monkeypatch.setattr('auth.get_current_acl', lambda: {'see_telemetry': {'leagues': ['other']}})
    with app.test_request_context('/api/mcp', environ_base={'REMOTE_ADDR': '192.168.1.100'}):
        with pytest.raises(PermissionError, match='restricted'):
            server.get_stats(track='Whilton Mill', date='2026-11-05', session_id='18_43_practice')
