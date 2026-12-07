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

import os
import re
import csv
import html
import math
import logging
from collections import Counter
from urllib.parse import unquote, quote, parse_qs
from typing import Any
from flask import Blueprint, render_template, abort, request, jsonify, Response, url_for, redirect
import werkzeug.wrappers as werkzeug_wrappers

from database import db, config
import aliases
import plot_config
import plot_handlers
from race_tools import sanitize
import pandas as pd
import numpy as np
import auth
import report_parser
import upload_handlers
import _telemetry_native
import telemetry_brtc
import telemetry_store


location_blueprint = Blueprint('location', __name__)
logger = logging.getLogger(__name__)


def _parse_lap_time(seconds: float) -> str:
    """Format seconds into M:SS.mmm format."""
    if not seconds or seconds <= 0:
        return 'Unknown'
    total_ms = round(seconds * 1000)
    if total_ms <= 0:
        return 'Unknown'
    m, rem_ms = divmod(total_ms, 60000)
    s, ms = divmod(rem_ms, 1000)
    if m > 0:
        return f'{m}:{s:02d}.{ms:03d}'
    return f'{s}.{ms:03d}'


def get_time_at_distance(points: list[dict], distance: float) -> float | None:
    """
    Interpolate time at a given distance from a list of points.

    Each point dict must contain:
    - 'dist': float (absolute distance in meters)
    - 'time': float (absolute time in seconds)
    """
    if not points:
        return None

    # Use numpy for clean linear interpolation. np.interp handles edge cases and sorting.
    dists = [p['dist'] for p in points]
    times = [p['time'] for p in points]
    return float(np.interp(distance, dists, times))


def parse_telemetry_csv(csv_path: str, track_data: dict | None = None) -> tuple[list, list[str], str | None]:
    """
    Parse pre-generated RaceBox CSV file into laps and columns.
    Returns:
        (list, list[str], str|None): A tuple containing:
            - A list of dictionaries, each representing a lap with metadata.
            - A list of available columns.
            - The driver name extracted from the 'Configuration' metadata header.
    """
    session_laps: dict[int, dict] = {}  # lap_num -> list of points metadata
    columns = []
    with open(csv_path, 'r', encoding='utf-8') as f:
        reader = csv.reader(f)
        rows = list(reader)

        # Find the blank line separator between metadata and data
        blank_idx = -1
        for i, row in enumerate(rows):
            if not row or all(cell.strip() == '' for cell in row):
                blank_idx = i
                break

        if blank_idx == -1 or blank_idx >= len(rows) - 1:
            return [], [], None

        metadata_rows = rows[:blank_idx]
        csv_rows = rows[blank_idx+1:]

        driver_name = None
        for row in metadata_rows:
            if row and len(row) >= 2 and row[0] in ('Driver name', 'Configuration'):
                driver_name = row[1]
                break

        # The row immediately following the empty line is the column names (headers).
        header = [col.strip() for col in csv_rows[0]]
        data_rows = csv_rows[1:]

        time_idx = header.index('Time') if 'Time' in header else -1
        lat_idx = header.index('Latitude') if 'Latitude' in header else -1
        lon_idx = header.index('Longitude') if 'Longitude' in header else -1
        lap_idx = header.index('Lap') if 'Lap' in header else -1

        dist_col_indices = []
        for dist_col in ['Lap Distance (m)', 'Lap Distance']:
            if dist_col in header:
                dist_col_indices.append(header.index(dist_col))

        speed_col_indices = [header.index('Speed')] if 'Speed' in header else []

        ref_lat, ref_lon, max_dist_m = upload_handlers.get_track_coordinate_reference(track_data, [], [])
        if ref_lat is None and lat_idx >= 0 and lon_idx >= 0:
            raw_lats = [upload_handlers.parse_coordinate(r[lat_idx]) for r in data_rows if len(r) > lat_idx]
            raw_lons = [upload_handlers.parse_coordinate(r[lon_idx]) for r in data_rows if len(r) > lon_idx]
            ref_lat, ref_lon, max_dist_m = upload_handlers.get_track_coordinate_reference(None, raw_lats, raw_lons)

        idx = 0
        has_data = [False] * len(header)
        for row in data_rows:
            if not row or len(row) < len(header):
                continue
            try:
                timestamp_str = row[time_idx] if time_idx >= 0 else None
                lat_val = row[lat_idx] if lat_idx >= 0 else None
                lon_val = row[lon_idx] if lon_idx >= 0 else None
                lap_val = row[lap_idx] if lap_idx >= 0 else None
                if not timestamp_str or lat_val is None or lon_val is None or lap_val is None:
                    continue

                # Check that coordinates are valid numbers and not uninitialized or outside track bounds.
                f_lat = float(lat_val)
                f_lon = float(lon_val)
                if not upload_handlers.is_coordinate_within_bounds(
                    f_lat, f_lon, ref_lat, ref_lon, max_dist_m
                ):
                    continue
                lap_num = int(lap_val)

                for c_i in range(len(header)):
                    if not has_data[c_i]:
                        val_clean = row[c_i].strip()
                        if val_clean and val_clean.lower() not in ('nan', 'none', 'null'):
                            try:
                                f_val = float(val_clean)
                                col_h = header[c_i]
                                is_finite_active = (
                                    col_h in telemetry_brtc.FINITE_ACTIVE_COLUMNS
                                    or ':' in col_h
                                )
                                if (is_finite_active and math.isfinite(f_val)) or f_val != 0.0:
                                    has_data[c_i] = True
                            except ValueError:
                                has_data[c_i] = True

                if lap_num not in session_laps:
                    session_laps[lap_num] = {
                        'lap_num': lap_num,
                        'start_idx': idx,
                        'end_idx': idx,
                        'times': [],
                        'dists': [],
                        'speeds': []
                    }

                session_laps[lap_num]['end_idx'] = idx

                t_part = timestamp_str.split('T', 1)[1].strip()
                if t_part.endswith(('Z', 'z')):
                    t_part = t_part[:-1]
                else:
                    tz_match = re.search(r'[+-]\d{2}:?\d{2}$', t_part)
                    if tz_match:
                        t_part = t_part[:tz_match.start()]
                h, m, s = t_part.split(':')
                total_sec = int(h) * 3600 + int(m) * 60 + float(s)
                session_laps[lap_num]['times'].append(total_sec)

                # Distance
                dist_val = None
                for dist_col_idx in dist_col_indices:
                    val_str = row[dist_col_idx]
                    if val_str != '':
                        try:
                            dist_val = float(val_str)
                            break
                        except ValueError:
                            pass
                if dist_val is not None:
                    session_laps[lap_num]['dists'].append(dist_val)

                # Speed
                speed_val = None
                for speed_col_idx in speed_col_indices:
                    val_str = row[speed_col_idx]
                    if val_str != '':
                        try:
                            speed_val = float(val_str)
                            break
                        except ValueError:
                            pass
                if speed_val is not None:
                    session_laps[lap_num]['speeds'].append(speed_val)

                idx += 1
            except (ValueError, KeyError, IndexError):
                continue

    laps_list = []
    sorted_laps = sorted(session_laps.items())

    has_outlap = False
    if len(sorted_laps) > 1 and sorted_laps[0][0] == 1:
        has_outlap = _detect_is_outlap(sorted_laps[0][1], sorted_laps[1][1])

    for i, (raw_lap, data) in enumerate(sorted_laps):
        times = data['times']
        lap_time_str = 'Unknown'
        if i < len(sorted_laps) - 1:
            # Start-to-start duration (Method B): difference between next lap start time and current lap start time
            duration = sorted_laps[i + 1][1]['times'][0] - times[0]
        elif len(times) > 1:
            # Fallback for the final lap in the session where no next lap exists
            duration = times[-1] - times[0]
        else:
            duration = 0.0

        if duration > 0:
            lap_time_str = _parse_lap_time(duration)

        if has_outlap:
            if i == 0:
                lap_num = 0
                is_outlap = True
                is_valid = False
            else:
                lap_num = i
                is_outlap = False
                is_valid = True
        else:
            lap_num = raw_lap
            is_outlap = (raw_lap == 0)
            is_valid = (raw_lap != 0)

        laps_list.append({
            'lap_num': lap_num,
            'raw_lap_num': raw_lap,
            'lap_time': lap_time_str,
            'is_valid': is_valid,
            'is_outlap': is_outlap,
            'start_idx': data['start_idx'],
            'end_idx': data['end_idx'],
            'dists': data['dists'],
            'times': times,
            'duration': duration
        })
    _filter_long_outlier_laps(laps_list)
    core_cols = {'Record', 'Time', 'Latitude', 'Longitude', 'Lap'}
    active_columns = [
        header[i] for i in range(len(header))
        if has_data[i] or header[i] in core_cols
    ]
    columns = active_columns if active_columns else list(header)
    return laps_list, columns, driver_name


def _detect_is_outlap(first_lap: dict, second_lap: dict) -> bool:
    """Detect whether the first lap of a telemetry session is an outlap from pits."""
    d0 = first_lap.get('dists', [])
    d1 = second_lap.get('dists', [])
    if not d0:
        return False

    # 1. Distance starts away from start/finish line (>20m) e.g. Lydd pit exit joins at ~117m
    starts_away = (d0[0] > 20.0) or (min(d0[:min(len(d0), 5)]) > 20.0)

    # 2. Distance covered is significantly shorter than the next lap (<90%)
    is_short = False
    if d1:
        span0 = max(d0) - min(d0)
        span1 = max(d1) - min(d1)
        if span1 > 0 and span0 < span1 * 0.9:
            is_short = True

    return starts_away or is_short


def _canonical_track_name(track: str | None) -> str:
    """Return the canonical track name for `track`, resolving aliases if necessary."""
    if not track:
        return ''
    track_info = db.get_track(track)
    if track_info and track_info.get('track_name'):
        return str(track_info['track_name'])
    return track.strip()


def _render_telemetry_meeting(
    league: str,
    class_name: str,
    date: str,
    track: str,
    session_id: str | None = None,
    track_conditions: str | None = None,
    is_report_mode: bool = False,
    report_title: str | None = None,
    report_html: str | None = None,
    report_state: dict | None = None,
    report_name: str | None = None,
    get_track_points_url: str | None = None
) -> str:
    acl = auth.get_current_acl()
    if not auth.can_see_telemetry(acl, league=league):
        abort(403, description='Access to telemetry data is restricted')

    track = _canonical_track_name(track)
    sessions = db.find_sessions(
        leagues=league, classes=class_name, date=date, track=track,
        track_conditions=track_conditions
    )
    if not sessions:
        abort(404)

    hero_names = plot_handlers.get_hero_names()
    df = db.load(
        leagues=league, classes=class_name, date=date, track=track,
        driver_names=tuple(hero_names), track_conditions=track_conditions
    )
    df_pen = db.load_penalties(
        leagues=league, classes=class_name, date=date, track=track,
        driver_names=tuple(hero_names), track_conditions=track_conditions
    )
    plot_titles = plot_handlers.get_meeting_plot_titles(df, df_pen)

    all_meetings = db.list_meetings(league)
    other_classes = sorted(list(set(m[0] for m in all_meetings if m[1] == date and m[2] == track)))

    # Find previous/next chronological meetings for the current class in this league
    meetings_for_class = db.list_meetings(league, class_name=class_name)
    meetings_for_class.sort(key=lambda m: m[1])

    current_idx = -1
    for i, m in enumerate(meetings_for_class):
        if m[1] == date and m[2] == track:
            current_idx = i
            break

    prev_meeting = meetings_for_class[current_idx - 1] if current_idx > 0 else None
    next_meeting = meetings_for_class[current_idx + 1] if current_idx < len(meetings_for_class) - 1 else None

    prev_meeting_url = url_for(
        'location.telemetry_view',
        league=league,
        class_name=class_name,
        date=prev_meeting[1],
        track=prev_meeting[2],
        track_conditions=track_conditions
    ) if prev_meeting else ''

    next_meeting_url = url_for(
        'location.telemetry_view',
        league=league,
        class_name=class_name,
        date=next_meeting[1],
        track=next_meeting[2],
        track_conditions=track_conditions
    ) if next_meeting else ''

    prev_meeting_title = f'{prev_meeting[1]} - {prev_meeting[2]}' if prev_meeting else ''
    next_meeting_title = f'{next_meeting[1]} - {next_meeting[2]}' if next_meeting else ''

    google_maps_api_key = config.get('google_maps_api_key', '')

    filter_session_ids: set[str] = set()
    if session_id and session_id != 'all':
        for sid in session_id.split(','):
            s_clean = sid.strip()
            if s_clean and s_clean != 'all':
                filter_session_ids.add(s_clean)

    # Check if this meeting folder has telemetry
    meeting_dir = sessions[0].meeting_dir
    has_telemetry = db.has_telemetry(meeting_dir)
    telemetry_dir = os.path.join(meeting_dir, 'telemetry')
    telemetry_sessions = []
    if has_telemetry:
        stems = telemetry_store.list_driver_stems(telemetry_dir)
        sanitized_heroes = [sanitize.sanitize_filename(h).lower() for h in hero_names]
        if sanitized_heroes:
            stems = [st for st in stems if any(h in st.lower() for h in sanitized_heroes)]
        seen_sids = set()
        for stem in stems:
            matched_sid = _match_session(stem, sessions)
            if matched_sid:
                seen_sids.add(matched_sid)
        for s in sessions:
            if s.session_id in seen_sids:
                if not filter_session_ids or s.session_id in filter_session_ids:
                    telemetry_sessions.append(s)
        has_telemetry = bool(telemetry_sessions)

    selected_sid_for_render = session_id
    if len(filter_session_ids) > 1:
        selected_sid_for_render = 'all'
    elif len(filter_session_ids) == 1:
        selected_sid_for_render = next(iter(filter_session_ids))

    if not get_track_points_url:
        track_points_kwargs: dict[str, Any] = {
            'league': league,
            'class_name': class_name,
            'date': date,
            'track': track,
        }
        if track_conditions:
            track_points_kwargs['track_conditions'] = track_conditions
        if session_id and ',' in session_id:
            track_points_kwargs['session_id'] = session_id
        get_track_points_url = url_for('location.get_track_points', **track_points_kwargs)

    return render_template(
        'kartsim_meeting.html',
        league=league,
        class_name=class_name,
        date=date,
        track=track,
        track_conditions=track_conditions,
        sessions=sessions,
        telemetry_sessions=telemetry_sessions,
        selected_session_id=selected_sid_for_render,
        session_id=session_id,
        get_track_points_url=get_track_points_url,
        plot_titles=plot_titles,
        available_classes=other_classes,
        google_maps_api_key=google_maps_api_key,
        has_telemetry=has_telemetry,
        prev_meeting_url=prev_meeting_url,
        next_meeting_url=next_meeting_url,
        prev_meeting_title=prev_meeting_title,
        next_meeting_title=next_meeting_title,
        is_report_mode=is_report_mode,
        report_title=report_title,
        report_html=report_html,
        report_state=report_state or {},
        report_name=report_name
    )


class TelemetrySessionItem:
    def __init__(
        self,
        session_id: str,
        session_name: str,
        session_start_datetime: str | None = None,
        league: str | None = None,
        class_name: str | None = None,
        date: str | None = None
    ):
        self.session_id = session_id
        self.session_name = session_name
        self.session_start_datetime = session_start_datetime
        self.league = league
        self.class_name = class_name
        self.date = date

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)


SESSION_URL_PATTERN = re.compile(
    r'(?:https?://[^/\s]+)?/(session|telemetry)/([^/\s?#]+)/([^/\s?#]+)/([^/\s?#]+)/([^/\s?#]+)'
    r'(?:/([^/\s?#]+))?/?(?:\?([^\s#]+))?(?:#([^\s]*))?'
)


def parse_session_urls(text: str) -> list[dict[str, Any]]:
    """Parse session and telemetry URLs from pasted text and extract session metadata."""
    results: list[dict[str, Any]] = []
    if not text:
        return results
    for match in SESSION_URL_PATTERN.finditer(text):
        kind, p1, p2, p3, p4, p5, qs, frag = match.groups()
        if kind == 'telemetry' and p1 in ('report', 'report_content'):
            continue
        if kind == 'session' and not p5:
            continue

        league = unquote(p1)
        class_name = unquote(p2)
        date = unquote(p3)
        track = unquote(p4)
        session_id = unquote(p5) if p5 else None

        query_params: dict[str, str] = {}
        if qs:
            parsed_qs = parse_qs(qs)
            for k, v in parsed_qs.items():
                query_params[k] = ','.join(v)
            if not session_id and 'session_id' in parsed_qs:
                raw_sids = parsed_qs['session_id']
                sids: list[str] = []
                for s in raw_sids:
                    sids.extend([item.strip() for item in s.split(',') if item.strip()])
                if sids:
                    for sid in sids:
                        results.append({
                            'league': league,
                            'class_name': class_name,
                            'date': date,
                            'track': track,
                            'session_id': sid,
                            'query_params': query_params,
                            'hash': f'#{frag}' if frag else '',
                            'original_url': match.group(0)
                        })
                    continue

        results.append({
            'league': league,
            'class_name': class_name,
            'date': date,
            'track': track,
            'session_id': session_id,
            'query_params': query_params,
            'hash': f'#{frag}' if frag else '',
            'original_url': match.group(0)
        })
    return results


def _resolve_report_session_params(meta: dict[str, Any], track: str | None = None) -> list[str]:
    """Extract or resolve 5-part session parameters from report metadata.

    Returns a list of 'league/class_name/date/track/session_id' strings,
    or an empty list if not a multi-session report.
    """
    if not meta:
        return []

    # 1. Direct 'sessions' list in metadata
    raw_sessions = meta.get('sessions')
    if raw_sessions and isinstance(raw_sessions, list):
        params: list[str] = []
        for s in raw_sessions:
            if not isinstance(s, str):
                continue
            s_clean = s.strip()
            parsed = parse_session_urls(s_clean)
            if parsed:
                p = parsed[0]
                if p.get('session_id'):
                    params.append(f"{p['league']}/{p['class_name']}/{p['date']}/{p['track']}/{p['session_id']}")
            elif s_clean.count('/') == 4:
                params.append(s_clean)
        if params:
            return params

    # 2. Check if session_id is a comma-separated list of multiple session IDs
    raw_session_id = meta.get('session_id')
    meta_track = meta.get('track') or track
    meta_date = meta.get('date')
    if raw_session_id and isinstance(raw_session_id, str) and ',' in raw_session_id and meta_track:
        sids = [s.strip() for s in raw_session_id.split(',') if s.strip() and s.strip() != 'all']
        if len(sids) > 1:
            found = db.find_sessions(date=meta_date, track=meta_track, session_id=sids)
            if not found or len(found) < len(sids):
                found = db.find_sessions(track=meta_track, session_id=sids)

            found_by_id: dict[str, Any] = {}
            for s in found:
                if s.session_id not in found_by_id:
                    found_by_id[s.session_id] = s

            if len(found_by_id) == len(sids):
                params = []
                meetings = set()
                for sid in sids:
                    s = found_by_id[sid]
                    cls = s.class_name[0] if isinstance(s.class_name, list) and s.class_name else str(s.class_name)
                    dt = s.date or meta_date or ''
                    trk = s.track_name or meta_track or ''
                    meetings.add((s.league, cls, dt))
                    params.append(f"{s.league}/{cls}/{dt}/{trk}/{s.session_id}")

                if len(meetings) > 1:
                    return params

    return []


def _render_multi_session_telemetry(
    track: str,
    session_params: list[str],
    is_report_mode: bool = False,
    report_title: str | None = None,
    report_html: str | None = None,
    report_state: dict[str, Any] | None = None,
    report_name: str | None = None
) -> str:
    acl = auth.get_current_acl()
    telemetry_sessions: list[TelemetrySessionItem] = []

    for param in session_params:
        parts = param.split('/')
        if len(parts) != 5:
            continue
        lg, cls, dt, trk, sid = parts
        if not auth.can_see_telemetry(acl, league=lg):
            abort(403, description=f'Access to telemetry data for league "{lg}" is restricted')

        sessions = db.find_sessions(leagues=lg, classes=cls, date=dt, track=trk)
        matching_s = next((s for s in sessions if s.session_id == sid), None) if sessions else None

        unique_sid = f"{lg}/{cls}/{dt}/{trk}/{sid}"
        s_name = matching_s.session_name if matching_s else sid
        full_name = f"{dt} {cls} - {s_name}"
        s_dt = matching_s.session_start_datetime if matching_s else None
        item = TelemetrySessionItem(
            session_id=unique_sid,
            session_name=full_name,
            session_start_datetime=s_dt,
            league=lg,
            class_name=cls,
            date=dt
        )
        telemetry_sessions.append(item)

    if not telemetry_sessions:
        abort(404, description='No valid sessions found')

    query_parts = [f"track={quote(track)}"]
    for sp in session_params:
        query_parts.append(f"session={quote(sp)}")
    get_track_points_url = f"/api/telemetry?{'&'.join(query_parts)}"

    google_maps_api_key = config.get('google_maps_api_key', '')
    primary_league = telemetry_sessions[0].league if telemetry_sessions else None
    primary_class = telemetry_sessions[0].class_name if telemetry_sessions else None
    primary_date = telemetry_sessions[0].date if telemetry_sessions else None

    return render_template(
        'kartsim_meeting.html',
        league=primary_league,
        class_name=primary_class,
        date=primary_date,
        track=track,
        track_conditions=None,
        sessions=telemetry_sessions,
        telemetry_sessions=telemetry_sessions,
        selected_session_id='all',
        session_id=None,
        get_track_points_url=get_track_points_url,
        plot_titles=[],
        available_classes=[],
        google_maps_api_key=google_maps_api_key,
        has_telemetry=True,
        prev_meeting_url='',
        next_meeting_url='',
        prev_meeting_title='',
        next_meeting_title='',
        is_report_mode=is_report_mode,
        report_title=report_title,
        report_html=report_html,
        report_state=report_state if report_state is not None else {},
        report_name=report_name
    )


@location_blueprint.route('/telemetry/<track>')
def telemetry_track_view(track: str) -> str | werkzeug_wrappers.Response | Response:
    session_params = request.args.getlist('session')
    report_param = request.args.get('report')
    is_report_mode = False
    report_title = None
    report_html = None
    report_state: dict[str, Any] = {}

    if report_param:
        res = report_parser.load_report(report_param)
        if res:
            meta, state, body = res
            is_report_mode = True
            report_title = meta.get('title', report_param)
            report_html = body
            report_state = state
            if not session_params:
                session_params = _resolve_report_session_params(meta, track)

    if not session_params:
        return redirect(url_for('location.telemetry_launcher'))

    return _render_multi_session_telemetry(
        track=track,
        session_params=session_params,
        is_report_mode=is_report_mode,
        report_title=report_title,
        report_html=report_html,
        report_state=report_state,
        report_name=report_param
    )


@location_blueprint.route('/telemetry/<league>/<class_name>/<path:date>/<track>')
def telemetry_view(league: str, class_name: str, date: str, track: str) -> str | werkzeug_wrappers.Response | Response:
    session_params = request.args.getlist('session')
    if session_params:
        return telemetry_track_view(track)

    acl = auth.get_current_acl()
    if not auth.can_see_telemetry(acl, league=league):
        abort(403, description='Access to telemetry data is restricted')

    canonical_track = _canonical_track_name(track)
    if canonical_track and canonical_track != track:
        reserved_keys = {'league', 'class_name', 'date', 'track'}
        query_params: dict[str, Any] = {
            k: v for k, v in request.args.items() if k not in reserved_keys
        }
        return redirect(url_for(
            'location.telemetry_view',
            league=league,
            class_name=class_name,
            date=date,
            track=canonical_track,
            **query_params
        ))

    session_id = request.args.get('session_id')
    report_param = request.args.get('report')
    track_conditions = request.args.get('track_conditions') or request.args.get('conditions')
    is_report_mode = False
    report_title = None
    report_html = None
    report_state = None

    if report_param:
        res = report_parser.load_report(report_param)
        if res:
            meta, state, body = res
            is_report_mode = True
            report_title = meta.get('title', report_param)
            report_html = body
            report_state = state
            if not session_id and meta.get('session_id'):
                session_id = meta.get('session_id')

    return _render_telemetry_meeting(
        league=league,
        class_name=class_name,
        date=date,
        track=track,
        session_id=session_id,
        track_conditions=track_conditions,
        is_report_mode=is_report_mode,
        report_title=report_title,
        report_html=report_html,
        report_state=report_state,
        report_name=report_param
    )


@location_blueprint.route('/telemetry', methods=['GET', 'POST'])
@location_blueprint.route('/telemetry/', methods=['GET', 'POST'])
def telemetry_launcher() -> str | werkzeug_wrappers.Response | Response:
    acl = auth.get_current_acl()
    if not auth.can_see_telemetry(acl):
        abort(403, description='Access to telemetry data is restricted')

    error = None
    input_text = ''

    if request.method == 'POST':
        input_text = request.form.get('session_links', '').strip()
    elif request.method == 'GET' and (request.args.get('links') or request.args.get('session')):
        input_text = request.args.get('links') or request.args.get('session') or ''

    if input_text:
        sessions = parse_session_urls(input_text)
        if not sessions:
            error = (
                "No valid session links found. Please paste URLs like "
                "https://brbrdb.brbrkitten.com/session/<league>/<class>/<date>/<track>/<session_id> or "
                "https://brbrdb.brbrkitten.com/telemetry/<league>/<class>/<date>/<track>"
            )
        else:
            tracks = list(dict.fromkeys(s['track'] for s in sessions))
            if len(tracks) > 1:
                error = (
                    f"Cannot open telemetry: sessions belong to different tracks: "
                    f"{', '.join(tracks)}. All sessions must be on the same track."
                )
            else:
                track = tracks[0]
                leagues = list(dict.fromkeys(s['league'] for s in sessions))
                for lg in leagues:
                    if not auth.can_see_telemetry(acl, league=lg):
                        abort(403, description=f'Access to telemetry data for league "{lg}" is restricted')

                meetings = list(dict.fromkeys((s['league'], s['class_name'], s['date']) for s in sessions))
                if len(meetings) == 1:
                    league = sessions[0]['league']
                    class_name = sessions[0]['class_name']
                    date = sessions[0]['date']
                    session_ids = list(dict.fromkeys(s['session_id'] for s in sessions if s.get('session_id')))
                    kwargs: dict[str, Any] = {
                        'league': league,
                        'class_name': class_name,
                        'date': date,
                        'track': track,
                    }
                    if session_ids:
                        kwargs['session_id'] = ','.join(session_ids)
                    if len(sessions) == 1 and sessions[0].get('query_params'):
                        for k, v in sessions[0]['query_params'].items():
                            if k not in kwargs and k != 'session_id':
                                kwargs[k] = v
                    target_url = url_for('location.telemetry_view', **kwargs)
                    if len(sessions) == 1 and sessions[0].get('hash'):
                        target_url += sessions[0]['hash']
                else:
                    session_params = []
                    for s in sessions:
                        if s.get('session_id'):
                            session_params.append(
                                f"{s['league']}/{s['class_name']}/{s['date']}/{s['track']}/{s['session_id']}"
                            )
                        else:
                            found = db.find_sessions(
                                leagues=s['league'], classes=s['class_name'], date=s['date'], track=s['track']
                            )
                            for fs in found:
                                cls = (
                                    fs.class_name[0]
                                    if isinstance(fs.class_name, list) and fs.class_name
                                    else str(fs.class_name)
                                )
                                session_params.append(
                                    f"{fs.league}/{cls}/{fs.date or s['date']}/{fs.track_name or s['track']}/"
                                    f"{fs.session_id}"
                                )
                    session_params = list(dict.fromkeys(session_params))
                    target_url = url_for(
                        'location.telemetry_track_view',
                        track=track,
                        session=session_params
                    )
                return redirect(target_url)

    return render_template(
        'telemetry_launcher.html',
        error=error,
        input_text=input_text
    )


@location_blueprint.route('/telemetry/report/<path:report_name>')
def telemetry_report_view(report_name: str) -> str:
    res = report_parser.load_report(report_name)
    if not res:
        abort(404)

    meta, state, body = res
    league = meta.get('league')
    class_name = meta.get('class_name') or meta.get('class')
    date = meta.get('date')
    track = meta.get('track')
    session_id = request.args.get('session_id') or meta.get('session_id')

    report_title = meta.get('title', report_name)
    if not isinstance(report_title, str):
        report_title = str(report_name)

    query_session_params = request.args.getlist('session')
    session_params = query_session_params or _resolve_report_session_params(meta, track)

    if session_params:
        target_track = track
        if not target_track:
            parts = session_params[0].split('/')
            if len(parts) == 5:
                target_track = parts[3]
        if not target_track:
            abort(400)
        return _render_multi_session_telemetry(
            track=target_track,
            session_params=session_params,
            is_report_mode=True,
            report_title=report_title,
            report_html=body,
            report_state=state,
            report_name=report_name
        )

    if (
        not isinstance(league, str)
        or not isinstance(class_name, str)
        or not isinstance(date, str)
        or not isinstance(track, str)
    ):
        abort(400)

    return _render_telemetry_meeting(
        league=league,
        class_name=class_name,
        date=date,
        track=track,
        session_id=session_id,
        is_report_mode=True,
        report_title=report_title,
        report_html=body,
        report_state=state,
        report_name=report_name
    )


@location_blueprint.route('/telemetry/report_content/<path:report_name>')
def telemetry_report_content(report_name: str) -> Response:
    acl = auth.get_current_acl()
    if not auth.can_see_telemetry(acl):
        abort(403, description='Access to telemetry data is restricted')

    res = report_parser.load_report(report_name)
    if not res:
        abort(404)

    meta, state, body = res
    session_params = _resolve_report_session_params(meta, meta.get('track'))
    if session_params:
        for param in session_params:
            parts = param.split('/')
            if len(parts) == 5 and not auth.can_see_telemetry(acl, league=parts[0]):
                abort(403, description='Access to telemetry data is restricted')
    else:
        meta_league = meta.get('league')
        if isinstance(meta_league, str) and meta_league:
            if not auth.can_see_telemetry(acl, league=meta_league):
                abort(403, description='Access to telemetry data is restricted')
    postmessage_script = """
<script>
  window.Telemetry = {
    jump: function(opts) {
      window.parent.postMessage(Object.assign({ type: 'telemetry_jump' }, opts || {}), '*');
    },
    setRange: function(startM, endM) {
      var r = (endM !== undefined) ? (startM + ',' + endM) : startM;
      window.parent.postMessage({ type: 'telemetry_jump', xlim: r }, '*');
    },
    focusMap: function(startM, endM) {
      var r = (endM !== undefined) ? (startM + ',' + endM) : startM;
      window.parent.postMessage({ type: 'telemetry_jump', mapRange: r }, '*');
    },
    focusRange: function(startM, endM) {
      var r = (endM !== undefined) ? (startM + ',' + endM) : startM;
      window.parent.postMessage({ type: 'telemetry_jump', focusRange: r }, '*');
    },
    togglePlot: function(plot) {
      window.parent.postMessage({ type: 'telemetry_jump', togglePlot: plot }, '*');
    },
    setPlots: function(plots) {
      window.parent.postMessage({
        type: 'telemetry_jump',
        plots: Array.isArray(plots) ? plots.join(',') : plots
      }, '*');
    },
    selectLaps: function(lapsA, lapsB) {
      window.parent.postMessage({
        type: 'telemetry_jump',
        lapsA: Array.isArray(lapsA) ? lapsA.join(',') : lapsA,
        lapsB: lapsB !== undefined ? (Array.isArray(lapsB) ? lapsB.join(',') : lapsB) : 'none'
      }, '*');
    }
  };

  document.addEventListener('click', function(e) {
    var sel = '[data-dist], [data-xlim], [data-range], [data-plot-range], [data-map-range], ' +
              '[data-map-focus], [data-center-map], [data-focus-map], [data-focus-range], ' +
              '[data-zoom-range], [data-lat], [data-lng], [data-turn], ' +
              '[data-laps], [data-laps-a], [data-laps-b], [data-tab], [data-rtab], ' +
              '[data-toggle-plot], [data-open-plot], [data-plots], [data-plot], ' +
              '[data-collapse-side-panel], [data-side-panel], [data-study], [data-overlays], ' +
              '[data-toggle-overlay], [data-tcol], [data-trajectory-color], [data-map-type]';
    var trigger = e.target.closest(sel);
    if (!trigger) return;
    var mapRange = trigger.dataset.mapRange || trigger.dataset.mapFocus ||
                   trigger.dataset.centerMap || trigger.dataset.focusMap;
    var collapsePanel = trigger.dataset.collapseSidePanel !== undefined
      ? (trigger.dataset.collapseSidePanel !== 'false' && trigger.dataset.collapseSidePanel !== '0')
      : undefined;
    window.parent.postMessage({
      type: 'telemetry_jump',
      dist: trigger.dataset.dist,
      xlim: trigger.dataset.xlim || trigger.dataset.range || trigger.dataset.plotRange,
      mapRange: mapRange,
      focusRange: trigger.dataset.focusRange || trigger.dataset.zoomRange,
      lat: trigger.dataset.lat,
      lng: trigger.dataset.lng,
      zoom: trigger.dataset.zoom,
      turn: trigger.dataset.turn,
      laps: trigger.dataset.laps,
      lapsA: trigger.dataset.lapsA,
      lapsB: trigger.dataset.lapsB,
      tab: trigger.dataset.tab,
      rtab: trigger.dataset.rtab,
      togglePlot: trigger.dataset.togglePlot,
      openPlot: trigger.dataset.openPlot,
      plots: trigger.dataset.plots || trigger.dataset.plot,
      tcol: trigger.dataset.tcol || trigger.dataset.trajectoryColor,
      mapType: trigger.dataset.mapType,
      study: trigger.dataset.study,
      overlays: trigger.dataset.overlays,
      toggleOverlay: trigger.dataset.toggleOverlay,
      collapseSidePanel: collapsePanel,
      sidePanel: trigger.dataset.sidePanel
    }, '*');
  });
</script>
"""
    katex_assets = r"""  <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.css">
  <script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.js"></script>
  <script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/contrib/auto-render.min.js"
    onload="renderKatexInReport()"></script>
  <script>
    function renderKatexInReport() {
      if (typeof renderMathInElement === 'function' && document.body) {
        renderMathInElement(document.body, {
          delimiters: [
            { left: '$$', right: '$$', display: true },
            { left: '\\[', right: '\\]', display: true },
            { left: '$', right: '$', display: false },
            { left: '\\(', right: '\\)', display: false }
          ],
          throwOnError: false
        });
      }
    }
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', renderKatexInReport);
    } else {
      renderKatexInReport();
    }
  </script>
"""

    def _inject_before_tag(html_doc: str, tag: str, content: str) -> str:
        m = re.search(rf'</{tag}\s*>', html_doc, re.IGNORECASE)
        if m:
            return html_doc[:m.start()] + content + html_doc[m.start():]
        return html_doc

    css_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static', 'css', 'telemetry_report.css')
    with open(css_path, 'r', encoding='utf-8') as f:
        css_content = f.read()
    inline_css = f"  <style>\n{css_content}\n  </style>"

    if '<html' not in body.lower() or '<head' not in body.lower():
        title = html.escape(str(meta.get('title', 'Telemetry Report')), quote=True)
        body = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{title}</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
{inline_css}
{katex_assets}</head>
<body class="report-iframe-body">
  {body}
  {postmessage_script}
</body>
</html>"""
    else:
        if 'katex.min.css' not in body.lower():
            injected = _inject_before_tag(body, 'head', katex_assets)
            if injected != body:
                body = injected
            else:
                body = _inject_before_tag(body, 'body', katex_assets)
        body = _inject_before_tag(body, 'body', postmessage_script)
        if 'telemetry_jump' not in body:
            body = body + postmessage_script

    return Response(body, mimetype='text/html')


def _get_display_name(csv_file: str) -> str:
    """Determine session name from filename or stem: e.g. 14_59_practice_alice_driver.csv"""
    name_parts = telemetry_store.strip_telemetry_suffix(csv_file).split('_')
    if len(name_parts) >= 3:
        return f'{name_parts[0]}:{name_parts[1]} {name_parts[2].capitalize()}'
    return csv_file


def _match_session(csv_file: str, sessions: list) -> str | None:
    """Find the matching official session ID for this telemetry file or stem."""
    stem = telemetry_store.strip_telemetry_suffix(csv_file)
    matching_sid = None
    best_match_len = -1
    for s in sessions:
        # We look for the longest session_id that is a prefix of the telemetry stem.
        # To avoid partial matches (e.g. "p" matching "practice"), we check for an underscore.
        sid = getattr(s, 'session_id', None)
        if not isinstance(sid, str):
            continue
        if stem.startswith(sid) and len(sid) > best_match_len:
            if len(stem) == len(sid) or stem[len(sid)] in ('_', '.'):
                matching_sid = sid
                best_match_len = len(sid)
    return matching_sid


def _override_with_official_laps(
    laps: list, df_official: pd.DataFrame, matching_sid: str | None, driver_name: str | None
) -> None:
    """Override GPS-calculated lap times with official ones if available."""
    if not matching_sid or not driver_name or df_official.empty or not laps:
        return

    # Filter official lap times for this session and driver
    clean_driver = driver_name.lower().strip()
    official_laps = df_official[
        (df_official['SessionID'] == matching_sid) &
        (df_official['Name'].str.lower().str.strip() == clean_driver)
    ]
    if official_laps.empty:
        official_laps = df_official[
            (df_official['SessionID'] == matching_sid) &
            (df_official['Name'].str.lower().str.contains(clean_driver, regex=False) |
             df_official['Name'].apply(lambda n: str(n).lower().strip() in clean_driver))
        ]

    if official_laps.empty:
        return

    # Build structured list of official laps sorted by Lap number
    official_laps = official_laps.sort_values(by='Lap')
    off_items: list[dict[str, Any]] = []
    lap_map: dict[int, dict[str, Any]] = {}
    for _, row in official_laps.iterrows():
        try:
            l_num = int(row['Lap'])
        except (ValueError, TypeError):
            continue
        l_time = row.get('LapTime')
        is_deleted = row.get('LapTimeDeleted', False)
        if pd.isna(is_deleted):
            is_deleted = False

        sec = row.get('LapTimeSeconds', 0.0)
        if pd.isna(sec) or sec is None:
            sec = 0.0
        else:
            sec = float(sec)

        if (pd.isna(l_time) or not l_time) and sec > 0:
            l_time = _parse_lap_time(sec)

        time_str = str(l_time) if (pd.notna(l_time) and l_time) else _parse_lap_time(sec)
        if sec == 0.0 and time_str:
            sec = sanitize.parse_time(time_str) or 0.0

        item = {
            'lap_num': l_num,
            'seconds': sec,
            'time': time_str,
            'is_valid': (not is_deleted) and (sec > 0)
        }
        off_items.append(item)
        lap_map[l_num] = item

    if not off_items:
        return

    N = len(laps)
    M = len(off_items)

    # Correlate official lap duration sequence against GPS lap durations
    best_shift = None
    best_avg_diff = float('inf')
    valid_off_count = sum(1 for item in off_items if item['seconds'] > 0)
    if valid_off_count == 0:
        return
    min_compare_count = min(3, valid_off_count)

    for shift in range(-(M - 1), N):
        diff_sum = 0.0
        compare_count = 0
        for i in range(N):
            j = i - shift
            if 0 <= j < M:
                off_sec = float(off_items[j]['seconds'] or 0.0)
                tel_dur = float(laps[i].get('duration', 0.0) or 0.0)
                if off_sec > 0 and tel_dur > 0:
                    diff_sum += abs(tel_dur - off_sec)
                    compare_count += 1

        if compare_count >= min_compare_count:
            avg_diff = diff_sum / compare_count
            if avg_diff < best_avg_diff:
                best_avg_diff = avg_diff
                best_shift = shift

    if best_shift is not None and best_avg_diff <= 1.5:
        for i in range(N):
            j = i - best_shift
            if j < 0:
                # Prior to official session start (e.g. outlaps, pit exit, formation/warmup lap)
                laps[i]['lap_num'] = 0
                laps[i]['is_outlap'] = True
                laps[i]['is_valid'] = False
            elif 0 <= j < M:
                # Matching official lap
                off = off_items[j]
                laps[i]['lap_num'] = off['lap_num']
                laps[i]['lap_time'] = off['time']
                laps[i]['is_valid'] = off['is_valid']
                laps[i]['is_outlap'] = False
            else:
                # After official session laps (e.g. cool-down lap, in-lap)
                laps[i]['is_valid'] = False
                laps[i]['is_outlap'] = False
    else:
        # Fallback to direct lap_num matching
        for lap in laps:
            l_num = lap['lap_num']
            if l_num in lap_map:
                lap['lap_time'] = lap_map[l_num]['time']
                lap['is_valid'] = lap_map[l_num]['is_valid']
            if lap.get('is_outlap'):
                lap['is_valid'] = False
    _filter_long_outlier_laps(laps)


def _filter_long_outlier_laps(laps: list[dict[str, Any]]) -> None:
    """Mark laps with duration > 10x median valid lap duration as invalid (e.g. stationary pit-wait laps)."""
    valid_durations: list[float] = []
    lap_durations: list[tuple[dict[str, Any], float]] = []
    for lap in laps:
        if lap.get('is_outlap') or not lap.get('is_valid', True):
            continue
        dur = float(lap.get('duration') or 0.0)
        l_time_str = lap.get('lap_time')
        if l_time_str and l_time_str != 'Unknown':
            parsed_sec = sanitize.parse_time(str(l_time_str))
            if parsed_sec and parsed_sec > 0:
                dur = float(parsed_sec)
        if dur > 0:
            valid_durations.append(dur)
            lap_durations.append((lap, dur))

    if not valid_durations:
        return
    median_dur = float(np.median(valid_durations))
    if median_dur <= 0:
        return
    for lap, dur in lap_durations:
        if dur > 10.0 * median_dur:
            lap['is_valid'] = False


def _compute_lap_segments(laps: list, sector_ends: list, turns: list) -> None:
    """Compute turn and sector times for each lap."""
    for lap in laps:
        dists = np.array(lap.get('dists', []))
        times = np.array(lap.get('times', []))
        if len(dists) == 0 or len(times) == 0:
            continue

        # Sector times
        lap['sector_times'] = []
        prev_dist = 0
        for s_end in sector_ends:
            t_start = float(np.interp(prev_dist, dists, times))
            t_end = float(np.interp(s_end, dists, times))
            lap['sector_times'].append(round(t_end - t_start, 3))
            prev_dist = s_end

        # Turn times
        lap['turn_times'] = []
        if turns:
            for i in range(len(turns)):
                turn = turns[i]
                prev_turn = turns[(i - 1 + len(turns)) % len(turns)]
                next_turn = turns[(i + 1) % len(turns)]

                # If turn 'start' exists, segment is [turn.start, next_turn.start] (straight after)
                # Otherwise, fallback to [prev_turn.end, turn.end] (straight before, backward compatible)
                turn_start = turn.get('start', prev_turn['end'])
                next_turn_start = next_turn.get('start', turn['end'])

                # Verify lap points actually cover the turn boundaries
                if next_turn_start > turn_start:
                    if dists[0] > turn_start + 5.0 or dists[-1] < next_turn_start - 5.0:
                        lap['turn_times'].append(0.0)
                        continue
                else:
                    # Wrap around finish line
                    if dists[-1] < turn_start - 5.0 or dists[0] > next_turn_start + 5.0:
                        lap['turn_times'].append(0.0)
                        continue

                t_start = float(np.interp(turn_start, dists, times))
                t_end = float(np.interp(next_turn_start, dists, times))

                dt = t_end - t_start
                if dt < 0:
                    # Wrap around finish line
                    duration = lap.get('duration') if lap.get('duration') is not None else (times[-1] - times[0])
                    dt += duration
                lap['turn_times'].append(round(dt, 3))


@location_blueprint.route('/api/telemetry')
def get_track_points() -> Response | tuple[Response, int]:
    # Check see_telemetry permission
    acl = auth.get_current_acl()
    track = request.args.get('track')
    session_params = request.args.getlist('session')

    if session_params:
        if not track:
            return jsonify({'error': 'Missing track parameter'}), 400
        track_data = db.get_track(track) or {}
        sector_ends = track_data.get('sector_end', [])
        turns = track_data.get('turns', [])
        lap_length = track_data.get('lap_length')

        hero_names = plot_handlers.get_hero_names()
        sanitized_heroes = [sanitize.sanitize_filename(h) for h in hero_names]

        raw_sids = request.args.getlist('session_id')
        filter_session_id = raw_sids[-1] if raw_sids else None
        if filter_session_id == 'all':
            filter_session_id = None

        all_session_data = []
        for param in session_params:
            parts = param.split('/')
            if len(parts) != 5:
                continue
            s_league, s_class, s_date, s_track, s_sid = parts
            unique_sid = f"{s_league}/{s_class}/{s_date}/{s_track}/{s_sid}"

            if filter_session_id and filter_session_id != unique_sid and filter_session_id != s_sid:
                continue

            if not auth.can_see_telemetry(acl, league=s_league):
                continue

            sessions = db.find_sessions(leagues=s_league, classes=s_class, date=s_date, track=s_track)
            if not sessions:
                continue

            meeting_dir = sessions[0].meeting_dir
            telemetry_dir = os.path.join(meeting_dir, 'telemetry')
            if not os.path.exists(telemetry_dir):
                continue

            driver_stems = telemetry_store.list_driver_stems(telemetry_dir)
            target_stem: str | None = None
            matching_s = next((s for s in sessions if s.session_id == s_sid), None)
            clean_s_sid = telemetry_store.strip_telemetry_suffix(s_sid)
            if clean_s_sid in driver_stems:
                target_stem = clean_s_sid
            else:
                candidates: list[str] = []
                for st in driver_stems:
                    if matching_s and _match_session(st, [matching_s]) == s_sid:
                        candidates.append(st)
                    elif _match_session(st, sessions) == s_sid:
                        candidates.append(st)
                    elif s_sid in st or s_sid in f'{st}.csv':
                        candidates.append(st)
                if candidates:
                    if sanitized_heroes:
                        target_stem = next(
                            (st for st in candidates if any(h in st.lower() for h in sanitized_heroes)),
                            candidates[0]
                        )
                    else:
                        target_stem = candidates[0]
            if not target_stem:
                continue

            if sanitized_heroes and not any(h in target_stem.lower() for h in sanitized_heroes):
                continue

            target_csv = f'{target_stem}.csv'
            laps, columns, driver_name = telemetry_store.load_session_laps_and_columns(
                telemetry_dir, target_stem, track_data=track_data, legacy_csv_parser=parse_telemetry_csv
            )
            if not laps:
                continue
            if not auth.can_see_telemetry(acl, league=s_league, driver=driver_name):
                continue

            df_official = db.load(leagues=s_league, classes=s_class, date=s_date, track=s_track)
            _override_with_official_laps(laps, df_official, s_sid, driver_name)

            for lap in laps:
                if lap.get('is_outlap'):
                    lap['is_valid'] = False
                elif not lap.get('is_valid', True):
                    continue
                elif lap_length:
                    dists = lap.get('dists', [])
                    if dists:
                        dist_covered = max(dists) - min(dists)
                        if dist_covered < lap_length * 0.9:
                            lap['is_valid'] = False
                        elif turns:
                            if not upload_handlers.is_lap_valid(np.array(dists), turns, lap_length):
                                lap['is_valid'] = False

            _compute_lap_segments(laps, sector_ends, turns)
            for lap in laps:
                lap.pop('dists', None)
                lap.pop('times', None)

            s_name = matching_s.session_name if matching_s else _get_display_name(target_csv)
            display_name = f"{s_date} {s_class} - {s_name}"
            cam_proj = (
                telemetry_store.extract_camera_projection(telemetry_dir, target_stem)
                or telemetry_store.normalize_camera_projection(
                    getattr(matching_s, 'camera_projection', None)
                )
            )
            entry_out: dict[str, Any] = {
                'session_id': unique_sid,
                'session_name': display_name,
                'driver_name': driver_name,
                'columns': columns,
                'laps': laps,
                'csv_file': target_csv
            }
            if cam_proj is not None:
                entry_out['camera_projection'] = cam_proj
            all_session_data.append(entry_out)

        return jsonify(all_session_data)

    league = request.args.get('league')
    if not auth.can_see_telemetry(acl, league=league):
        return jsonify({'error': 'Access to the telemetry data is restricted'}), 403
    class_name = request.args.get('class_name')
    date = request.args.get('date')
    raw_sids = request.args.getlist('session_id')
    filter_session_id = raw_sids[-1] if raw_sids else None
    filter_session_ids: set[str] = set()
    if filter_session_id and filter_session_id != 'all':
        for sid in filter_session_id.split(','):
            s_clean = sid.strip()
            if s_clean and s_clean != 'all':
                filter_session_ids.add(s_clean)
    track_conditions = request.args.get('track_conditions') or request.args.get('conditions')

    if not league or not class_name or not date or not track:
        return jsonify({'error': 'Missing parameters'}), 400

    track = _canonical_track_name(track)
    sessions = db.find_sessions(
        leagues=league, classes=class_name, date=date, track=track,
        track_conditions=track_conditions
    )
    if not sessions:
        return jsonify([])

    meeting_dir = sessions[0].meeting_dir
    telemetry_dir = os.path.join(meeting_dir, 'telemetry')

    if not os.path.exists(telemetry_dir):
        return jsonify([])

    all_session_data = []

    driver_stems = telemetry_store.list_driver_stems(telemetry_dir)

    hero_names = plot_handlers.get_hero_names()
    sanitized_heroes = [sanitize.sanitize_filename(h) for h in hero_names]

    df_official = db.load(
        leagues=league, classes=class_name, date=date, track=track,
        track_conditions=track_conditions
    )
    track_data = db.get_track(track) or {}

    sector_ends = track_data.get('sector_end', [])
    turns = track_data.get('turns', [])
    lap_length = track_data.get('lap_length')

    valid_sids = {s.session_id for s in sessions}
    sessions_by_sid = {s.session_id: s for s in sessions}
    parsed_items: list[dict[str, Any]] = []

    for stem in driver_stems:
        csv_file = f'{stem}.csv'
        if sanitized_heroes:
            # Check if any hero name is part of the stem
            if not any(h in stem.lower() for h in sanitized_heroes):
                continue

        matching_sid = _match_session(stem, sessions)
        if track_conditions:
            if not matching_sid or matching_sid not in valid_sids:
                continue

        if filter_session_ids:
            clean_file = stem
            matches_filter = (
                (matching_sid and matching_sid in filter_session_ids) or
                csv_file in filter_session_ids or
                clean_file in filter_session_ids or
                any(fsid in csv_file for fsid in filter_session_ids)
            )
            if not matches_filter:
                continue

        display_name = _get_display_name(csv_file)

        laps, columns, driver_name = telemetry_store.load_session_laps_and_columns(
            telemetry_dir, stem, track_data=track_data, legacy_csv_parser=parse_telemetry_csv
        )
        if laps:
            if not auth.can_see_telemetry(acl, league=league, driver=driver_name):
                continue
            _override_with_official_laps(laps, df_official, matching_sid, driver_name)

            # Mark laps as invalid based on distance and turns (automatic check)
            for lap in laps:
                if lap.get('is_outlap'):
                    lap['is_valid'] = False
                elif not lap.get('is_valid', True):
                    continue
                elif lap_length:
                    dists = lap.get('dists', [])
                    if dists:
                        dist_covered = max(dists) - min(dists)
                        if dist_covered < lap_length * 0.9:
                            lap['is_valid'] = False
                        elif turns:
                            if not upload_handlers.is_lap_valid(np.array(dists), turns, lap_length):
                                lap['is_valid'] = False

            _compute_lap_segments(laps, sector_ends, turns)

            # Clean up temporary arrays before JSON encoding to keep payload minimal
            for lap in laps:
                lap.pop('dists', None)
                lap.pop('times', None)
            matched_s = sessions_by_sid.get(matching_sid) if matching_sid else None
            cam_proj = (
                telemetry_store.extract_camera_projection(telemetry_dir, stem)
                or telemetry_store.normalize_camera_projection(
                    getattr(matched_s, 'camera_projection', None)
                )
            )
            parsed_items.append({
                'matching_sid': matching_sid,
                'csv_file': csv_file,
                'display_name': display_name,
                'columns': columns,
                'laps': laps,
                'driver_name': driver_name,
                'camera_projection': cam_proj,
            })

    sid_counts: Counter[str] = Counter()
    for item in parsed_items:
        matching_sid = item.get('matching_sid')
        csv_file_val = str(item['csv_file'])
        clean_file = csv_file_val[:-4] if csv_file_val.endswith('.csv') else csv_file_val
        sid_val = str(matching_sid) if matching_sid else clean_file
        sid_counts[sid_val] += 1

    distinct_drivers = {
        str(item['driver_name']) for item in parsed_items if item.get('driver_name')
    }
    has_multiple_drivers = len(distinct_drivers) > 1

    for item in parsed_items:
        matching_sid_raw = item.get('matching_sid')
        matching_sid = str(matching_sid_raw) if matching_sid_raw is not None else None
        csv_file_str = str(item['csv_file'])
        clean_name = csv_file_str[:-4] if csv_file_str.endswith('.csv') else csv_file_str
        sid_val = matching_sid if matching_sid else clean_name
        driver_name_raw = item.get('driver_name')
        driver_name = str(driver_name_raw) if driver_name_raw is not None else None
        display_name = str(item['display_name'])

        is_disambiguated = (
            sid_counts[sid_val] > 1 or
            (matching_sid is not None and any(fsid.startswith(f"{matching_sid}_") for fsid in filter_session_ids))
        )
        if is_disambiguated:
            if driver_name:
                final_session_id = f"{sid_val}_{sanitize.sanitize_filename(driver_name)}"
            else:
                final_session_id = clean_name
        else:
            final_session_id = matching_sid or csv_file_str

        if has_multiple_drivers and driver_name:
            if driver_name.lower() not in display_name.lower():
                final_session_name = f"{display_name} ({driver_name})"
            else:
                final_session_name = display_name
        else:
            final_session_name = display_name

        entry_item: dict[str, Any] = {
            'session_id': final_session_id,
            'session_name': final_session_name,
            'driver_name': driver_name,
            'columns': item['columns'],
            'laps': item['laps'],
            'csv_file': csv_file_str
        }
        if item.get('camera_projection') is not None:
            entry_item['camera_projection'] = item['camera_projection']
        all_session_data.append(entry_item)

    return jsonify(all_session_data)


def _should_smooth_channel(channel: str) -> bool:
    """
    Check if the channel name corresponds to g-force, slide, force, or tyre load.
    """
    smooth_columns = {
        # g-force
        "gforcelat", "gforcelon", "gforcevert",
        # slide
        "slide pct fl", "slide pct fr", "slide pct rl", "slide pct rr",
        # force
        "lat force fl", "lat force fr", "lat force rl", "lat force rr",
        "long force fl", "long force fr", "long force rl", "long force rr",
        "lat force front", "lat force rear",
        "long force front", "long force rear",
        # tyre load
        "tyre load fl", "tyre load fr", "tyre load rl", "tyre load rr"
    }
    return channel.lower() in smooth_columns


def smooth_telemetry_data(values: list[float]) -> list[float]:
    """
    Apply a 5-sample moving average smoothing window to the values.
    Uses a centered window of size 5 (index - 2 to index + 2).
    NaN values are ignored when computing the average in the window.
    If the original value at the index is NaN, it remains NaN.
    """
    return _telemetry_native.smooth_values(values)


def _resolve_target_driver_stem(
    telemetry_dir: str,
    sessions: list[Any],
    session_id: str,
    csv_file_param: str | None = None,
    driver_param: str | None = None,
) -> str | None:
    """Resolve a requested session_id / csv_file / driver query into a safe driver_stem in telemetry_dir."""
    driver_stems = telemetry_store.list_driver_stems(telemetry_dir)
    if not driver_stems:
        return None

    if csv_file_param:
        clean_csv = telemetry_store.strip_telemetry_suffix(csv_file_param)
        if clean_csv in driver_stems:
            return clean_csv

    clean_sid = telemetry_store.strip_telemetry_suffix(session_id)
    if session_id in driver_stems:
        return session_id
    if clean_sid in driver_stems:
        return clean_sid

    matching_stems = [
        st for st in driver_stems
        if _match_session(st, sessions) == session_id or st.startswith(f'{clean_sid}_')
    ]
    if not matching_stems:
        return None

    target_stem: str | None = None
    if driver_param:
        clean_driver = sanitize.sanitize_filename(driver_param).lower()
        target_stem = next((st for st in matching_stems if clean_driver in st.lower()), None)
    if not target_stem:
        hero_names = plot_handlers.get_hero_names()
        sanitized_heroes = [sanitize.sanitize_filename(h) for h in hero_names]
        if sanitized_heroes:
            target_stem = next(
                (st for st in matching_stems if any(h in st.lower() for h in sanitized_heroes)),
                None,
            )
    if not target_stem:
        target_stem = matching_stems[0]
    return target_stem


@location_blueprint.route('/api/telemetry/channel')
def get_telemetry_channel() -> Response | tuple[Response, int]:
    # Check see_telemetry permission
    acl = auth.get_current_acl()
    session_id = request.args.get('session_id')
    channel = request.args.get('channel')
    league = request.args.get('league')
    class_name = request.args.get('class_name')
    date = request.args.get('date')
    track = request.args.get('track')

    if session_id and '/' in session_id:
        parts = session_id.split('/')
        if len(parts) == 5:
            league, class_name, date, track, session_id = parts

    if not auth.can_see_telemetry(acl, league=league):
        return jsonify({'error': 'Access to the telemetry data is restricted'}), 403

    if not league or not class_name or not date or not track or not session_id or not channel:
        return jsonify({'error': 'Missing parameters'}), 400

    track = _canonical_track_name(track)
    sessions = db.find_sessions(leagues=league, classes=class_name, date=date, track=track)
    if not sessions:
        return jsonify({'error': 'Session not found'}), 404

    meeting_dir = sessions[0].meeting_dir
    telemetry_dir = os.path.join(meeting_dir, 'telemetry')
    if not os.path.exists(telemetry_dir):
        return jsonify({'error': 'Telemetry directory not found'}), 404

    try:
        os.listdir(telemetry_dir)
    except OSError:
        return jsonify({'error': 'Failed to read telemetry directory'}), 500

    target_stem = _resolve_target_driver_stem(
        telemetry_dir,
        sessions,
        session_id,
        csv_file_param=request.args.get('csv_file'),
        driver_param=request.args.get('driver'),
    )
    if not target_stem:
        return jsonify({'error': 'Unauthorized or invalid session ID'}), 403

    driver_name = telemetry_store.extract_driver_name(telemetry_dir, target_stem)
    if not auth.can_see_telemetry(acl, league=league, driver=driver_name):
        return jsonify({'error': 'Access to the telemetry data is restricted'}), 403

    track_data = db.get_track(track) if track else None
    binary_payload = telemetry_store.serve_channel_payload(
        telemetry_dir,
        target_stem,
        channel,
        league=league,
        track_data=track_data,
    )

    response = Response(binary_payload, mimetype='application/octet-stream')
    response.headers['Content-Encoding'] = 'br'
    response.headers['Content-Length'] = str(len(binary_payload))
    return response


@location_blueprint.route('/api/telemetry/export_csv')
def export_telemetry_csv() -> Response | tuple[Response, int]:
    """Generate and stream a RaceTools CSV on demand from .brtc / .active/ / legacy .csv."""
    acl = auth.get_current_acl()
    session_id = request.args.get('session_id')
    league = request.args.get('league')
    class_name = request.args.get('class_name')
    date = request.args.get('date')
    track = request.args.get('track')

    if session_id and '/' in session_id:
        parts = session_id.split('/')
        if len(parts) == 5:
            league, class_name, date, track, session_id = parts

    if not auth.can_see_telemetry(acl, league=league):
        return jsonify({'error': 'Access to the telemetry data is restricted'}), 403

    if not league or not class_name or not date or not track or not session_id:
        return jsonify({'error': 'Missing parameters'}), 400

    track = _canonical_track_name(track)
    sessions = db.find_sessions(leagues=league, classes=class_name, date=date, track=track)
    if not sessions:
        return jsonify({'error': 'Session not found'}), 404

    meeting_dir = sessions[0].meeting_dir
    telemetry_dir = os.path.join(meeting_dir, 'telemetry')
    if not os.path.exists(telemetry_dir):
        return jsonify({'error': 'Telemetry directory not found'}), 404

    target_stem = _resolve_target_driver_stem(
        telemetry_dir,
        sessions,
        session_id,
        csv_file_param=request.args.get('csv_file'),
        driver_param=request.args.get('driver'),
    )
    if not target_stem:
        return jsonify({'error': 'Unauthorized or invalid session ID'}), 403

    driver_name = telemetry_store.extract_driver_name(telemetry_dir, target_stem)
    if not auth.can_see_telemetry(acl, league=league, driver=driver_name):
        return jsonify({'error': 'Access to the telemetry data is restricted'}), 403

    track_data = db.get_track(track) if track else None
    csv_text = telemetry_store.export_session_csv(telemetry_dir, target_stem, track_data=track_data)
    if csv_text is None:
        return jsonify({'error': 'Telemetry data not found'}), 404

    response = Response(csv_text, mimetype='text/csv')
    response.headers['Content-Disposition'] = f'attachment; filename="{target_stem}.csv"'
    return response


@location_blueprint.route('/api/track_data')
def get_track_data() -> Response | tuple[Response, int]:
    track_name = request.args.get('track')
    if not track_name:
        return jsonify({'error': 'Missing track parameter'}), 400

    data = db.get_track(track_name)
    if not data:
        return jsonify({'error': f'Track data not found for {track_name}'}), 404

    return jsonify(data)


@location_blueprint.route('/api/track_progression')
def get_track_progression() -> Response | tuple[Response, int]:
    league = request.args.get('league')
    class_name = request.args.get('class_name')
    track = request.args.get('track')
    date = request.args.get('date', '')

    if not league or not class_name or not track:
        return jsonify({'error': 'Missing required parameters'}), 400

    acl = auth.get_current_acl()
    if not auth.can_see_telemetry(acl, league=league):
        return jsonify({'error': 'Access to the telemetry data is restricted'}), 403

    canonical_track = _canonical_track_name(track) or track
    sessions = db.find_sessions(leagues=league, classes=class_name, track=canonical_track)

    hero_names = tuple(plot_handlers.get_hero_names())
    load_names = hero_names if (aliases.is_sim_league(league) and hero_names) else None
    df = db.load(
        leagues=league,
        classes=class_name,
        track=canonical_track,
        driver_names=load_names,
    )

    empty_payload = {
        'league': league,
        'class_name': class_name,
        'track': canonical_track,
        'current_date': date,
        'plots': [],
    }
    if df is None or df.empty or 'LapTimeSeconds' not in df.columns or 'Lap' not in df.columns:
        return jsonify(empty_payload)

    plot_df = df[(df['LapTimeSeconds'] > 0) & (df['Lap'] > 0)].copy()
    if plot_df.empty:
        return jsonify(empty_payload)

    if 'LapTimeDeleted' in plot_df.columns:
        plot_df['LapTimeDeleted'] = plot_df['LapTimeDeleted'].fillna(False).astype(bool)
    else:
        plot_df['LapTimeDeleted'] = False
    for col in ('Date', 'SessionName', 'SessionID', 'Name', 'TrackConditions'):
        if col in plot_df.columns:
            plot_df[col] = plot_df[col].fillna('').astype(str)
        else:
            plot_df[col] = ''

    # Precompute per-date telemetry availability and track condition sets.
    telemetry_dir_cache: dict[str, bool] = {}
    date_has_telemetry: dict[str, bool] = {}
    date_conditions: dict[str, set[str]] = {}
    for s in sessions:
        s_date = str(s.date)
        meeting_dir = getattr(s, 'meeting_dir', None)
        if meeting_dir:
            if meeting_dir not in telemetry_dir_cache:
                telemetry_dir_cache[meeting_dir] = bool(db.has_telemetry(meeting_dir))
            if telemetry_dir_cache[meeting_dir]:
                date_has_telemetry[s_date] = True
        else:
            date_has_telemetry.setdefault(s_date, False)
        cond_val = getattr(s, 'track_conditions', None)
        if cond_val:
            date_conditions.setdefault(s_date, set()).add(str(cond_val))

    def _build_date_url(d: str, cond: str | None) -> tuple[str, bool]:
        has_tel = date_has_telemetry.get(d, False)
        if has_tel:
            kwargs: dict[str, Any] = {
                'league': league,
                'class_name': class_name,
                'date': d,
                'track': canonical_track,
            }
            if cond and len(date_conditions.get(d, set())) > 1:
                kwargs['track_conditions'] = cond
            return url_for('location.telemetry_view', **kwargs), True
        return url_for(
            'meeting_view',
            league=league,
            class_name=class_name,
            date=d,
            track=canonical_track,
        ), False

    recorded_conditions = set(s.track_conditions for s in sessions if s.track_conditions)

    def _condition_sort_key(c: str) -> tuple[int, str]:
        c_lower = c.lower().strip()
        if 'dry' in c_lower:
            rank = 0
        elif 'damp' in c_lower:
            rank = 1
        elif 'wet' in c_lower:
            rank = 2
        else:
            rank = 3
        return (rank, c)

    sorted_conditions = sorted(list(recorded_conditions), key=_condition_sort_key)

    condition_groups: list[tuple[str, str | None, pd.DataFrame]] = []
    if sorted_conditions:
        for cond in sorted_conditions:
            cond_df = plot_df[plot_df['TrackConditions'] == cond]
            if not cond_df.empty:
                condition_groups.append((f'{cond} Conditions', cond, cond_df))
    if not condition_groups:
        condition_groups.append(('All Conditions', None, plot_df))

    plots: list[dict[str, Any]] = []
    for title, group_cond, cond_df in condition_groups:
        ymin = round(float(plot_config.get_ymin(cond_df['LapTimeSeconds'])), 3)
        yrange = float(plot_config.get_yrange(league, class_name, cond_df['LapTimeSeconds']))
        ymax = round(ymin + yrange, 3)

        dates_payload: list[dict[str, Any]] = []
        for d in sorted(cond_df['Date'].unique()):
            day_df = cond_df[cond_df['Date'] == d]
            valid_df = day_df[~day_df['LapTimeDeleted']]
            best_source = valid_df if not valid_df.empty else day_df
            best_lap = round(float(best_source['LapTimeSeconds'].min()), 3)

            is_race_mask = day_df['SessionName'].str.contains('final|heat', case=False, na=False, regex=True)
            pace_mask = (is_race_mask | (day_df['Lap'] > 1)) & (~day_df['LapTimeDeleted'])
            pace_df = day_df[pace_mask]
            pace = round(float(pace_df['LapTimeSeconds'].mean()), 3) if not pace_df.empty else None

            day_sorted = day_df.sort_values(['SessionID', 'Lap'])
            laps: list[dict[str, Any]] = []
            for row in day_sorted.to_dict('records'):
                lap_item: dict[str, Any] = {
                    't': round(float(row['LapTimeSeconds']), 3),
                    'lap': int(row['Lap']),
                    'session': str(row['SessionName']),
                    'session_id': str(row['SessionID']),
                    'driver': str(row['Name']),
                }
                if bool(row['LapTimeDeleted']):
                    lap_item['deleted'] = True
                laps.append(lap_item)

            non_empty_sids = {sid for sid in day_df['SessionID'] if sid}
            session_count = len(non_empty_sids) if non_empty_sids else 1
            url, has_tel = _build_date_url(d, group_cond)

            dates_payload.append({
                'date': d,
                'url': url,
                'has_telemetry': has_tel,
                'is_current': bool(date and d == date),
                'best_lap': best_lap,
                'pace': pace,
                'lap_count': int(len(valid_df)),
                'session_count': session_count,
                'laps': laps,
            })

        overall_best = min(entry['best_lap'] for entry in dates_payload)
        plots.append({
            'condition': group_cond,
            'title': title,
            'ymin': ymin,
            'ymax': ymax,
            'best_lap': overall_best,
            'dates': dates_payload,
        })

    return jsonify({
        'league': league,
        'class_name': class_name,
        'track': canonical_track,
        'current_date': date,
        'plots': plots,
    })
