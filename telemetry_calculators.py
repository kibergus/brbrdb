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

"""Versioned derived-channel calculator registry and provenance checker for .derived.brtc.

Calculators operate purely on vectorized numpy float64 column dictionaries from
{driver_stem}.primary.brtc (and optional {driver_stem}.aux.<stream>.brtc files),
recording their algorithm version and input dependency hash inside .derived.brtc's
manifest so stale derived files can be regenerated without touching raw telemetry.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import math
import os
from dataclasses import dataclass
from typing import Any, Callable

import numpy as np

from race_tools import assetto_corsa, rfactor, track_data as rt_track_data
import _telemetry_native
import telemetry_brtc

logger = logging.getLogger(__name__)


@dataclass
class CalculatorContext:
    """Shared execution context passed to all derived calculators for one driver session."""
    primary_cols: dict[str, np.ndarray]
    derived_cols: dict[str, np.ndarray]
    metadata: dict[str, Any]
    track_info: dict[str, Any]
    aux_brtc_paths: dict[str, str]
    laps: list[dict[str, Any]]
    course_deg: np.ndarray | None = None


@dataclass(frozen=True)
class RegisteredCalculator:
    """Descriptor for a versioned derived-channel calculator."""
    name: str
    version: int
    deps_fn: Callable[[dict[str, Any], dict[str, Any], dict[str, str]], str]
    compute_fn: Callable[[CalculatorContext], list[str]]


CALCULATOR_REGISTRY: list[RegisteredCalculator] = []


def register_calculator(
    name: str,
    version: int,
    deps_fn: Callable[[dict[str, Any], dict[str, Any], dict[str, str]], str],
) -> Callable[[Callable[[CalculatorContext], list[str]]], Callable[[CalculatorContext], list[str]]]:
    """Decorator registering a versioned derived telemetry calculator in execution order."""
    def _decorator(
        fn: Callable[[CalculatorContext], list[str]],
    ) -> Callable[[CalculatorContext], list[str]]:
        CALCULATOR_REGISTRY.append(
            RegisteredCalculator(name=name, version=version, deps_fn=deps_fn, compute_fn=fn)
        )
        return fn
    return _decorator


def _stable_sha256(obj: Any) -> str:
    payload = json.dumps(obj, sort_keys=True, separators=(',', ':'), default=str).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()[:16]


def resolve_simulator_origin(
    metadata: dict[str, Any],
    resolved_track_name: str,
) -> rt_track_data.TrackOrigin | None:
    """Resolve simulator TrackOrigin from explicit metadata fields or built-in track tables."""
    league = str(metadata.get('league') or '')
    track_name = str(metadata.get('track_name') or resolved_track_name or '')
    lat_raw = metadata.get('track_origin_lat')
    lon_raw = metadata.get('track_origin_lon')
    heading_raw = metadata.get('track_origin_heading', 0.0)

    if lat_raw is not None and lon_raw is not None:
        lat = float(lat_raw)
        lon = float(lon_raw)
        heading = float(heading_raw) if heading_raw is not None else 0.0
        if league in ('acevo', 'ac'):
            ac_origin: assetto_corsa.AssettoCorsaTrackOrigin | None = None
            for cand_name in (resolved_track_name, track_name):
                if not cand_name:
                    continue
                try:
                    ac_origin = assetto_corsa.get_track_origin(cand_name)
                    break
                except ValueError:
                    pass
            if ac_origin is None:
                return None
            return assetto_corsa.AssettoCorsaTrackOrigin(
                lat=lat, lon=lon, correction=ac_origin.correction, heading=heading
            )
        return rfactor.RFactorTrackOrigin(lat=lat, lon=lon, heading=heading)

    for cand_name in (resolved_track_name, track_name):
        if not cand_name:
            continue
        try:
            if league == 'kartsim':
                return rfactor.get_track_origin(cand_name)
            if league in ('acevo', 'ac'):
                return assetto_corsa.get_track_origin(cand_name)
        except ValueError:
            pass
    return None


def compute_gps_from_local_xz(
    x_arr: np.ndarray,
    z_arr: np.ndarray,
    origin: rt_track_data.TrackOrigin,
) -> tuple[np.ndarray, np.ndarray]:
    """Convert simulator local (x, z) meter arrays to GPS (Latitude, Longitude) arrays."""
    x_f = np.asarray(x_arr, dtype=np.float64)
    z_f = np.asarray(z_arr, dtype=np.float64)
    n = len(x_f)
    lat_arr = np.full(n, np.nan, dtype=np.float64)
    lon_arr = np.full(n, np.nan, dtype=np.float64)
    valid = np.isfinite(x_f) & np.isfinite(z_f)
    if not np.any(valid):
        return lat_arr, lon_arr

    origin_type = type(origin)
    if origin_type is rfactor.RFactorTrackOrigin or origin_type is assetto_corsa.AssettoCorsaTrackOrigin:
        east = x_f[valid].copy()
        north = z_f[valid].copy() if origin_type is rfactor.RFactorTrackOrigin else -z_f[valid]

        angle_deg = origin.correction.angle_deg - origin.heading
        if angle_deg != 0.0:
            angle_rad = math.radians(angle_deg)
            cos_a = math.cos(angle_rad)
            sin_a = math.sin(angle_rad)
            east_rot = east * cos_a - north * sin_a
            north_rot = east * sin_a + north * cos_a
            east, north = east_rot, north_rot

        east += origin.correction.east_m
        north += origin.correction.north_m
        m_per_deg_lat, m_per_deg_lon = rt_track_data.wgs84_meters_per_degree(origin.lat)
        lat_arr[valid] = origin.lat + (north / m_per_deg_lat)
        lon_arr[valid] = origin.lon + (east / m_per_deg_lon)
        return lat_arr, lon_arr

    for i in np.where(valid)[0]:
        p_lat, p_lon = origin.to_gps(float(x_f[i]), float(z_f[i]))
        lat_arr[i] = p_lat
        lon_arr[i] = p_lon
    return lat_arr, lon_arr


def compute_course_deg(lat_arr: np.ndarray, lon_arr: np.ndarray) -> np.ndarray:
    """Compute compass course over ground (degrees, unwrapped sign matching atan2(dlon, dlat))."""
    n = len(lat_arr)
    course = np.zeros(n, dtype=np.float64)
    if n == 0:
        return course
    valid_coords = np.isfinite(lat_arr) & np.isfinite(lon_arr) & ~((lat_arr == 0.0) & (lon_arr == 0.0))
    last_valid_idx: int | None = None
    for i in range(n):
        if not valid_coords[i]:
            course[i] = course[last_valid_idx] if last_valid_idx is not None else 0.0
            continue
        if last_valid_idx is not None:
            dlat = float(lat_arr[i] - lat_arr[last_valid_idx])
            dlon = float(lon_arr[i] - lon_arr[last_valid_idx]) * math.cos(math.radians(float(lat_arr[i])))
            if dlat != 0.0 or dlon != 0.0:
                course[i] = math.degrees(math.atan2(dlon, dlat))
            else:
                course[i] = course[last_valid_idx]
        else:
            course[i] = 0.0
        last_valid_idx = i

    first_valid_idxs = np.where(valid_coords)[0]
    if len(first_valid_idxs) > 0 and first_valid_idxs[0] > 0:
        course[:first_valid_idxs[0]] = course[first_valid_idxs[0]]
    return course


def format_lap_time_str(seconds: float) -> str:
    """Format seconds into M:SS.mmm or SS.mmm matching location_handlers._parse_lap_time."""
    if not seconds or seconds <= 0.0:
        return 'Unknown'
    total_ms = round(seconds * 1000)
    if total_ms <= 0:
        return 'Unknown'
    m, rem_ms = divmod(total_ms, 60000)
    s, ms = divmod(rem_ms, 1000)
    if m > 0:
        return f'{m}:{s:02d}.{ms:03d}'
    return f'{s}.{ms:03d}'


def detect_is_outlap(d0: np.ndarray, d1: np.ndarray | None) -> bool:
    """Detect whether the first lap of a session is a pit outlap."""
    valid0 = d0[np.isfinite(d0)]
    if valid0.size == 0:
        return False
    head_n = min(int(valid0.size), 5)
    starts_away = bool(valid0[0] > 20.0 or np.min(valid0[:head_n]) > 20.0)
    is_short = False
    if d1 is not None:
        valid1 = d1[np.isfinite(d1)]
        if valid1.size > 0:
            span0 = float(np.max(valid0) - np.min(valid0))
            span1 = float(np.max(valid1) - np.min(valid1))
            if span1 > 0.0 and span0 < span1 * 0.9:
                is_short = True
    return starts_away or is_short


def build_laps_manifest(
    lap_col: np.ndarray,
    lap_distance_m: np.ndarray,
    time_arr: np.ndarray,
) -> list[dict[str, Any]]:
    """Build the per-lap index manifest matching location_handlers.parse_telemetry_csv."""
    n = len(lap_col)
    if n == 0:
        return []

    lap_ints = np.round(np.nan_to_num(lap_col, nan=1.0)).astype(np.int64)
    session_laps: dict[int, dict[str, Any]] = {}
    for idx in range(n):
        t_val = float(time_arr[idx]) if idx < len(time_arr) else math.nan
        if math.isnan(t_val):
            continue
        l_num = int(lap_ints[idx])
        entry = session_laps.get(l_num)
        if entry is None:
            session_laps[l_num] = {
                'raw_lap_num': l_num,
                'start_idx': idx,
                'end_idx': idx,
                'first_time': t_val,
                'last_time': t_val,
                'count': 1,
            }
        else:
            entry['end_idx'] = idx
            entry['last_time'] = t_val
            entry['count'] += 1

    sorted_laps = sorted(session_laps.items())
    if not sorted_laps:
        return []

    has_outlap = False
    if len(sorted_laps) > 1 and sorted_laps[0][0] == 1:
        s0, e0 = sorted_laps[0][1]['start_idx'], sorted_laps[0][1]['end_idx']
        s1, e1 = sorted_laps[1][1]['start_idx'], sorted_laps[1][1]['end_idx']
        has_outlap = detect_is_outlap(lap_distance_m[s0:e0 + 1], lap_distance_m[s1:e1 + 1])

    laps_list: list[dict[str, Any]] = []
    for i, (raw_lap, data) in enumerate(sorted_laps):
        if i < len(sorted_laps) - 1:
            duration = float(sorted_laps[i + 1][1]['first_time'] - data['first_time'])
        elif data['count'] > 1:
            duration = float(data['last_time'] - data['first_time'])
        else:
            duration = 0.0

        lap_time_str = format_lap_time_str(duration) if duration > 0.0 else 'Unknown'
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
            'start_idx': int(data['start_idx']),
            'end_idx': int(data['end_idx']),
            'duration': duration,
        })

    valid_durs = [
        float(lp['duration']) for lp in laps_list
        if not lp['is_outlap'] and lp['is_valid'] and lp['duration'] > 0.0
    ]
    if valid_durs:
        med = float(np.median(valid_durs))
        if med > 0.0:
            for lp in laps_list:
                if not lp['is_outlap'] and lp['is_valid'] and float(lp['duration']) > 10.0 * med:
                    lp['is_valid'] = False

    return laps_list


def compute_gyro_slip_arrays(
    time_arr: np.ndarray,
    yaw_rate_arr: np.ndarray,
    glat_arr: np.ndarray | None,
    course: np.ndarray,
    speeds_ms: np.ndarray,
    distance_to_rear_axle: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Vector-input equivalent of upload_handlers.compute_gyro_rear_slip_angle."""
    n = len(time_arr)
    if n == 0:
        return np.zeros(0, dtype=np.float64), np.zeros(0, dtype=np.float64)

    dts = np.full(n, 0.1, dtype=np.float64)
    if n > 1:
        raw_dt = np.diff(time_arr)
        valid_dt = np.isfinite(raw_dt) & (raw_dt > 0.0) & (raw_dt <= 1.0)
        dts[1:] = np.where(valid_dt, raw_dt, 0.1)

    is_valid_yaw = np.isfinite(yaw_rate_arr)
    if not np.any(is_valid_yaw):
        return course.copy(), np.full(n, np.nan, dtype=np.float64)

    yaw_rates = np.where(is_valid_yaw, yaw_rate_arr, 0.0)
    glat = (
        np.where(np.isfinite(glat_arr), glat_arr, 0.0)
        if glat_arr is not None
        else np.zeros(n, dtype=np.float64)
    )

    heading = np.zeros(n, dtype=np.float64)
    slip_rear = np.full(n, np.nan, dtype=np.float64)

    moving_idxs = np.where((speeds_ms > 3.0) & is_valid_yaw)[0]
    start_idx = int(moving_idxs[0]) if len(moving_idxs) > 0 else 0
    init_course = float(course[start_idx]) if len(course) > start_idx else 0.0
    heading[:start_idx + 1] = init_course

    bias = 0.0
    bias_samples: list[float] = []

    def _calc_slip(cog: float, head: float, v: float, yr: float, b_val: float) -> float:
        if v < 2.0:
            return 0.0
        beta_cam_deg = (cog - head + 180.0) % 360.0 - 180.0
        beta_cam_rad = math.radians(beta_cam_deg)
        vx_cam = v * math.cos(beta_cam_rad)
        vy_cam = v * math.sin(beta_cam_rad)
        omega_rad = math.radians(-(yr - b_val))
        vy_rear = vy_cam - omega_rad * distance_to_rear_axle
        vx_rear = max(vx_cam, 0.5)
        return math.degrees(math.atan2(vy_rear, vx_rear))

    for k in range(0, start_idx + 1):
        if is_valid_yaw[k]:
            slip_rear[k] = _calc_slip(
                float(course[k]), float(heading[k]), float(speeds_ms[k]), float(yaw_rates[k]), bias
            )

    for i in range(start_idx + 1, n):
        cog = float(course[i])
        v = float(speeds_ms[i])
        if not is_valid_yaw[i]:
            heading[i] = cog
            slip_rear[i] = np.nan
            continue

        dt = float(dts[i])
        yr = float(yaw_rates[i])
        lat_g = float(glat[i])

        if not is_valid_yaw[i - 1]:
            heading[i - 1] = course[i - 1]

        dpsi = -(yr - bias) * dt
        psi_pred = (float(heading[i - 1]) + dpsi) % 360.0

        is_straight = (v > 6.0) and (abs(yr) < 4.0) and (abs(lat_g) < 0.25)
        if is_straight:
            err = (cog - psi_pred + 180.0) % 360.0 - 180.0
            heading[i] = (psi_pred + 0.3 * err) % 360.0
            bias_samples.append(yr)
            if len(bias_samples) > 50:
                bias_samples.pop(0)
            bias = float(np.median(bias_samples))
        else:
            heading[i] = psi_pred

        slip_rear[i] = _calc_slip(cog, float(heading[i]), v, yr, bias)

    return heading, slip_rear


def compute_gyro_force_arrays(
    time_arr: np.ndarray,
    yaw_rate_arr: np.ndarray,
    glat_arr: np.ndarray | None,
    glon_arr: np.ndarray | None,
    steer_arr: np.ndarray | None,
    speeds_ms: np.ndarray,
    distance_to_rear_axle: float | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Vector-input equivalent of upload_handlers.compute_gyro_forces."""
    n = len(time_arr)
    if n == 0:
        empty = np.zeros(0, dtype=np.float64)
        return empty, empty.copy(), empty.copy(), empty.copy()

    wheelbase_m = 1.04
    g_acc = 9.80665
    if distance_to_rear_axle is not None and 0.1 < distance_to_rear_axle < wheelbase_m:
        b_dist = float(distance_to_rear_axle)
    else:
        b_dist = 0.42 * wheelbase_m
    a_dist = wheelbase_m - b_dist
    w_f = b_dist / wheelbase_m
    w_r = a_dist / wheelbase_m
    k_z = 0.48 * wheelbase_m
    moment_coeff = (k_z ** 2) / (wheelbase_m * g_acc)

    dts = np.full(n, 0.1, dtype=np.float64)
    if n > 1:
        raw_dt = np.diff(time_arr)
        valid_dt = np.isfinite(raw_dt) & (raw_dt > 0.0) & (raw_dt <= 1.0)
        dts[1:] = np.where(valid_dt, raw_dt, 0.1)

    is_valid_yaw = np.isfinite(yaw_rate_arr)
    if not np.any(is_valid_yaw):
        nan_arr = np.full(n, np.nan, dtype=np.float64)
        return nan_arr, nan_arr.copy(), nan_arr.copy(), nan_arr.copy()

    yaw_rates_rad = np.radians(np.where(is_valid_yaw, yaw_rate_arr, 0.0))

    d_omega_z = np.zeros(n, dtype=np.float64)
    for i in range(1, n):
        if is_valid_yaw[i] and is_valid_yaw[i - 1]:
            d_omega_z[i] = float(yaw_rates_rad[i] - yaw_rates_rad[i - 1]) / float(dts[i])
    if n > 1 and is_valid_yaw[0] and is_valid_yaw[1]:
        d_omega_z[0] = d_omega_z[1]

    smoothed_d_omega = np.full(n, np.nan, dtype=np.float64)
    for i in range(n):
        if not is_valid_yaw[i]:
            continue
        win = [
            float(d_omega_z[j])
            for j in range(max(0, i - 2), min(n, i + 3))
            if is_valid_yaw[j]
        ]
        smoothed_d_omega[i] = float(np.mean(win)) if win else 0.0

    f_yf = np.full(n, np.nan, dtype=np.float64)
    f_yr = np.full(n, np.nan, dtype=np.float64)
    f_xf = np.full(n, np.nan, dtype=np.float64)
    f_xr = np.full(n, np.nan, dtype=np.float64)

    for i in range(n):
        if not is_valid_yaw[i]:
            continue
        if glat_arr is not None and np.isfinite(glat_arr[i]):
            lat_g = float(glat_arr[i])
        else:
            lat_g = (float(speeds_ms[i]) * float(yaw_rates_rad[i])) / g_acc

        lon_g = float(glon_arr[i]) if (glon_arr is not None and np.isfinite(glon_arr[i])) else 0.0
        moment_term = moment_coeff * float(smoothed_d_omega[i])

        fy_front = w_f * lat_g + moment_term
        fy_rear = w_r * lat_g - moment_term

        if steer_arr is not None and np.isfinite(steer_arr[i]):
            delta_rad = math.radians(float(steer_arr[i]))
        else:
            v = float(speeds_ms[i])
            if v > 2.0:
                delta_rad = max(-0.5, min(0.5, (wheelbase_m * float(yaw_rates_rad[i])) / v))
            else:
                delta_rad = 0.0

        sin_delta = math.sin(delta_rad)
        f_yf[i] = fy_front
        f_yr[i] = fy_rear
        f_xf[i] = -fy_front * sin_delta
        f_xr[i] = lon_g + fy_front * sin_delta

    return f_yf, f_yr, f_xf, f_xr


# ---------------------------------------------------------------------------
# Registered Calculators
# ---------------------------------------------------------------------------

def _deps_sim_local_to_gps(
    metadata: dict[str, Any], track_info: dict[str, Any], _aux: dict[str, str]
) -> str:
    resolved_track_name = str(
        (track_info or {}).get('track_name') or metadata.get('track_name') or ''
    )
    try:
        origin = resolve_simulator_origin(metadata, resolved_track_name)
    except ValueError:
        origin = None
    resolved_origin = (
        [
            origin.lat,
            origin.lon,
            origin.heading,
            origin.correction.north_m,
            origin.correction.east_m,
            origin.correction.angle_deg,
        ]
        if origin is not None
        else None
    )
    return _stable_sha256({
        'league': metadata.get('league'),
        'track_name': metadata.get('track_name'),
        'track_configuration': metadata.get('track_configuration'),
        'origin_lat': metadata.get('track_origin_lat'),
        'origin_lon': metadata.get('track_origin_lon'),
        'origin_heading': metadata.get('track_origin_heading'),
        'db_origin': track_info.get('origin') if track_info else None,
        'resolved_origin': resolved_origin,
    })


@register_calculator('sim_local_to_gps', version=1, deps_fn=_deps_sim_local_to_gps)
def _calc_sim_local_to_gps(ctx: CalculatorContext) -> list[str]:
    if 'x' not in ctx.primary_cols or 'z' not in ctx.primary_cols:
        return []
    has_raw_gps = (
        'Latitude' in ctx.primary_cols
        and 'Longitude' in ctx.primary_cols
        and bool(np.any(np.isfinite(ctx.primary_cols['Latitude']) & (ctx.primary_cols['Latitude'] != 0.0)))
    )
    if has_raw_gps:
        return []
    resolved_track = str((ctx.track_info or {}).get('track_name') or ctx.metadata.get('track_name') or '')
    try:
        origin = resolve_simulator_origin(ctx.metadata, resolved_track)
    except ValueError:
        origin = None
    if origin is None:
        return []
    lat_arr, lon_arr = compute_gps_from_local_xz(ctx.primary_cols['x'], ctx.primary_cols['z'], origin)
    ctx.derived_cols['Latitude'] = lat_arr
    ctx.derived_cols['Longitude'] = lon_arr
    return ['Latitude', 'Longitude']


def _deps_track_lap_indexing(
    metadata: dict[str, Any], track_info: dict[str, Any], _aux: dict[str, str]
) -> str:
    return _stable_sha256({
        'sim_deps': _deps_sim_local_to_gps(metadata, track_info, _aux),
        'lap_length': track_info.get('lap_length') if track_info else None,
        'center_line': track_info.get('center_line') if track_info else None,
    })


@register_calculator('track_lap_indexing', version=1, deps_fn=_deps_track_lap_indexing)
def _calc_track_lap_indexing(ctx: CalculatorContext) -> list[str]:
    lat_arr = ctx.derived_cols.get('Latitude', ctx.primary_cols.get('Latitude'))
    lon_arr = ctx.derived_cols.get('Longitude', ctx.primary_cols.get('Longitude'))
    time_arr = ctx.primary_cols.get('Time', np.zeros(0, dtype=np.float64))
    n = len(time_arr)
    if n == 0:
        return []

    if lat_arr is None or lon_arr is None:
        lat_arr = np.full(n, np.nan, dtype=np.float64)
        lon_arr = np.full(n, np.nan, dtype=np.float64)

    course = compute_course_deg(lat_arr, lon_arr)
    ctx.course_deg = course

    written: list[str] = []
    if 'Direction of Travel' in ctx.primary_cols:
        valid_coords = np.isfinite(lat_arr) & np.isfinite(lon_arr) & ~((lat_arr == 0.0) & (lon_arr == 0.0))
        raw_dot = ctx.primary_cols['Direction of Travel']
        dot_out = np.where(valid_coords | np.isfinite(raw_dot), course % 360.0, np.nan)
        ctx.derived_cols['Direction of Travel'] = dot_out
        written.append('Direction of Travel')

    centerline = ctx.track_info.get('center_line') if ctx.track_info else None
    has_valid_coords = bool(np.any(np.isfinite(lat_arr) & np.isfinite(lon_arr)))
    if centerline and has_valid_coords:
        cl_lat = np.array([p['lat'] for p in centerline], dtype=np.float64)
        cl_lon = np.array([p['lon'] for p in centerline], dtype=np.float64)
        cl_dist = np.array([p['dist'] for p in centerline], dtype=np.float64)
        lap_length = float(ctx.track_info.get('lap_length', 1000.0))
        lap_col_int = _telemetry_native.detect_lap_crossings(
            lat_arr, lon_arr, cl_lat, cl_lon, cl_dist, lap_length
        )
        lap_dist_m = _telemetry_native.interpolate_lap_distances(
            lat_arr, lon_arr, lap_col_int, cl_lat, cl_lon, cl_dist, lap_length
        )
        lap_col = lap_col_int.astype(np.float64)
    else:
        raw_lap = ctx.primary_cols.get('Lap')
        if raw_lap is not None:
            lap_col = np.where(np.isfinite(raw_lap) & (raw_lap >= 0.0), np.round(raw_lap), 1.0)
        else:
            lap_col = np.ones(n, dtype=np.float64)
        raw_dist = ctx.primary_cols.get('Lap Distance')
        if raw_dist is None:
            raw_dist = ctx.primary_cols.get('Lap Distance (m)')
        lap_dist_m = raw_dist.copy() if raw_dist is not None else np.full(n, np.nan, dtype=np.float64)

    ctx.derived_cols['Lap'] = lap_col
    ctx.derived_cols['Lap Distance'] = lap_dist_m
    ctx.laps = build_laps_manifest(lap_col, lap_dist_m, time_arr)
    written.extend(['Lap', 'Lap Distance'])
    return written


def _canonical_negate_mask(
    qx: float, qy: float, qz: float, qw: float
) -> bool:
    eps = 1e-12
    for comp in (qw, qz, qy, qx):
        if abs(comp) > eps:
            return comp < 0.0
    return False


def rotate_ned_quats_by_yaw_deg(
    qx: np.ndarray,
    qy: np.ndarray,
    qz: np.ndarray,
    qw: np.ndarray,
    yaw_offset_deg: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Rotate NED + FRD quaternions clockwise around +Z Down with hemisphere continuity."""
    n = len(qx)
    nan_arr = np.full(n, np.nan, dtype=np.float64)
    ox = nan_arr.copy()
    oy = nan_arr.copy()
    oz = nan_arr.copy()
    ow = nan_arr.copy()
    if n == 0:
        return ox, oy, oz, ow

    valid = np.isfinite(qx) & np.isfinite(qy) & np.isfinite(qz) & np.isfinite(qw)
    q_norm = np.sqrt(np.where(valid, qx * qx + qy * qy + qz * qz + qw * qw, 1.0))
    valid &= q_norm > 1e-6
    if not np.any(valid):
        return ox, oy, oz, ow

    safe_norm = np.where(valid, q_norm, 1.0)
    iqx = np.where(valid, qx / safe_norm, 0.0)
    iqy = np.where(valid, qy / safe_norm, 0.0)
    iqz = np.where(valid, qz / safe_norm, 0.0)
    iqw = np.where(valid, qw / safe_norm, 1.0)

    if yaw_offset_deg != 0.0:
        half = 0.5 * math.radians(yaw_offset_deg)
        s = math.sin(half)
        c = math.cos(half)
        rx = c * iqx - s * iqy
        ry = c * iqy + s * iqx
        rz = c * iqz + s * iqw
        rw = c * iqw - s * iqz
    else:
        rx, ry, rz, rw = iqx, iqy, iqz, iqw

    if n > 1:
        pair_valid = valid[:-1] & valid[1:]
        dots = rx[:-1] * rx[1:] + ry[:-1] * ry[1:] + rz[:-1] * rz[1:] + rw[:-1] * rw[1:]
        neg_steps = np.zeros(n, dtype=np.int8)
        neg_steps[1:] = np.where(pair_valid & (dots < 0.0), 1, 0)
        sign_arr = 1.0 - 2.0 * (np.cumsum(neg_steps) & 1)
    else:
        sign_arr = np.ones(n, dtype=np.float64)

    rx = rx * sign_arr
    ry = ry * sign_arr
    rz = rz * sign_arr
    rw = rw * sign_arr

    prev_valid = np.concatenate(([False], valid[:-1]))
    next_valid = np.concatenate((valid[1:], [False]))
    seg_starts = np.flatnonzero(valid & ~prev_valid)
    seg_ends = np.flatnonzero(valid & ~next_valid) + 1
    for s_idx, e_idx in zip(seg_starts, seg_ends):
        if _canonical_negate_mask(
            float(rx[s_idx]), float(ry[s_idx]), float(rz[s_idx]), float(rw[s_idx])
        ):
            rx[s_idx:e_idx] = -rx[s_idx:e_idx]
            ry[s_idx:e_idx] = -ry[s_idx:e_idx]
            rz[s_idx:e_idx] = -rz[s_idx:e_idx]
            rw[s_idx:e_idx] = -rw[s_idx:e_idx]

    ox[valid] = rx[valid]
    oy[valid] = ry[valid]
    oz[valid] = rz[valid]
    ow[valid] = rw[valid]
    return ox, oy, oz, ow


def _resolve_local_ned_yaw_offset_deg(ctx: CalculatorContext) -> float:
    """Resolve clockwise yaw offset (deg) from Game North to True WGS84 Geodetic North."""
    resolved_track = str((ctx.track_info or {}).get('track_name') or ctx.metadata.get('track_name') or '')
    try:
        origin = resolve_simulator_origin(ctx.metadata, resolved_track)
    except ValueError:
        origin = None
    if origin is not None:
        return float(origin.local_ned_yaw_offset_deg())

    lat_arr = ctx.derived_cols.get('Latitude', ctx.primary_cols.get('Latitude'))
    lon_arr = ctx.derived_cols.get('Longitude', ctx.primary_cols.get('Longitude'))
    x_arr = ctx.primary_cols.get('x')
    z_arr = ctx.primary_cols.get('z')
    affine = _build_local_xz_to_gps_affine(ctx.metadata, resolved_track, lat_arr, lon_arr, x_arr, z_arr)
    if affine is not None:
        league = str(ctx.metadata.get('league') or '').lower()
        gn_z = -1.0 if league in ('ac', 'acevo', 'acr') else 1.0
        brg = _world_xz_to_gps_bearing(
            np.array([0.0], dtype=np.float64),
            np.array([gn_z], dtype=np.float64),
            affine,
        )
        if np.isfinite(brg[0]):
            return float(brg[0])
    return 0.0


def _ned_quat_to_heading_deg(
    qx: np.ndarray,
    qy: np.ndarray,
    qz: np.ndarray,
    qw: np.ndarray,
) -> np.ndarray:
    """Compute compass heading [0, 360) clockwise from North for NED + FRD quaternions."""
    n = len(qx)
    out = np.full(n, np.nan, dtype=np.float64)
    valid = np.isfinite(qx) & np.isfinite(qy) & np.isfinite(qz) & np.isfinite(qw)
    q_norm = np.sqrt(np.where(valid, qx * qx + qy * qy + qz * qz + qw * qw, 1.0))
    valid &= q_norm > 1e-6
    if not np.any(valid):
        return out

    iqx = qx[valid] / q_norm[valid]
    iqy = qy[valid] / q_norm[valid]
    iqz = qz[valid] / q_norm[valid]
    iqw = qw[valid] / q_norm[valid]

    d_north = 1.0 - 2.0 * (iqy * iqy + iqz * iqz)
    d_east = 2.0 * (iqw * iqz + iqx * iqy)
    h_ok = np.hypot(d_east, d_north) > 1e-9
    out[valid] = np.where(h_ok, np.degrees(np.arctan2(d_east, d_north)) % 360.0, np.nan)
    return out


@register_calculator('sim_local_quat_to_ned', version=1, deps_fn=_deps_sim_local_to_gps)
def _calc_sim_local_quat_to_ned(ctx: CalculatorContext) -> list[str]:
    p = ctx.primary_cols
    has_ori = all(k in p for k in ('Local Ori Quat X', 'Local Ori Quat Y', 'Local Ori Quat Z', 'Local Ori Quat W'))
    has_cam = all(k in p for k in ('Local Cam Quat X', 'Local Cam Quat Y', 'Local Cam Quat Z', 'Local Cam Quat W'))
    if not has_ori and not has_cam:
        return []

    yaw_offset_deg = _resolve_local_ned_yaw_offset_deg(ctx)
    written: list[str] = []

    if has_ori:
        ox, oy, oz, ow = rotate_ned_quats_by_yaw_deg(
            p['Local Ori Quat X'], p['Local Ori Quat Y'], p['Local Ori Quat Z'], p['Local Ori Quat W'],
            yaw_offset_deg,
        )
        if any(np.any(np.isfinite(arr)) for arr in (ox, oy, oz, ow)):
            ctx.derived_cols['Ori Quat X'] = ox
            ctx.derived_cols['Ori Quat Y'] = oy
            ctx.derived_cols['Ori Quat Z'] = oz
            ctx.derived_cols['Ori Quat W'] = ow
            written.extend(['Ori Quat X', 'Ori Quat Y', 'Ori Quat Z', 'Ori Quat W'])

    if has_cam:
        cx, cy, cz, cw = rotate_ned_quats_by_yaw_deg(
            p['Local Cam Quat X'], p['Local Cam Quat Y'], p['Local Cam Quat Z'], p['Local Cam Quat W'],
            yaw_offset_deg,
        )
        if any(np.any(np.isfinite(arr)) for arr in (cx, cy, cz, cw)):
            ctx.derived_cols['Cam Quat X'] = cx
            ctx.derived_cols['Cam Quat Y'] = cy
            ctx.derived_cols['Cam Quat Z'] = cz
            ctx.derived_cols['Cam Quat W'] = cw
            written.extend(['Cam Quat X', 'Cam Quat Y', 'Cam Quat Z', 'Cam Quat W'])

    return written


def _deps_sim_quat_kinematics(
    metadata: dict[str, Any], track_info: dict[str, Any], _aux: dict[str, str]
) -> str:
    return _deps_sim_local_to_gps(metadata, track_info, _aux)


@register_calculator('sim_quat_kinematics', version=3, deps_fn=_deps_sim_quat_kinematics)
def _calc_sim_quat_kinematics(ctx: CalculatorContext) -> list[str]:
    p = ctx.primary_cols
    d = ctx.derived_cols
    has_quat = any(k in d or k in p for k in ('Ori Quat X', 'q_x', 'Ori Quat W'))
    if not has_quat:
        return []
    n = len(p.get('Time', np.zeros(0)))
    if n == 0:
        return []

    def _col(primary_key: str, alt_key: str) -> np.ndarray | None:
        if primary_key in d:
            return d[primary_key]
        if primary_key in p:
            return p[primary_key]
        return p.get(alt_key)

    q_x = _col('Ori Quat X', 'q_x')
    q_y = _col('Ori Quat Y', 'q_y')
    q_z = _col('Ori Quat Z', 'q_z')
    q_w = _col('Ori Quat W', 'q_w')
    if q_x is None or q_y is None or q_z is None or q_w is None:
        return []

    course_val = (ctx.course_deg if ctx.course_deg is not None else np.zeros(n)) % 360.0
    quat_hdg = _ned_quat_to_heading_deg(q_x, q_y, q_z, q_w)
    kart_heading = np.where(np.isfinite(quat_hdg), quat_hdg, course_val)

    ctx.derived_cols['Kart Heading'] = kart_heading
    ctx.derived_cols['Yaw'] = kart_heading.copy()
    written = ['Kart Heading', 'Yaw']

    has_toe = any(k in p for k in ('Toe FL', 'toe_fl'))
    if has_toe:
        toe_fl = np.where(np.isfinite(p.get('Toe FL', p.get('toe_fl', np.zeros(n)))),
                          p.get('Toe FL', p.get('toe_fl', np.zeros(n))), 0.0)
        toe_fr = np.where(np.isfinite(p.get('Toe FR', p.get('toe_fr', np.zeros(n)))),
                          p.get('Toe FR', p.get('toe_fr', np.zeros(n))), 0.0)
        wa_fl = np.degrees(toe_fl)
        wa_fr = np.degrees(toe_fr)
        slip_front = (course_val - (kart_heading + (wa_fl + wa_fr) / 2.0) + 180.0) % 360.0 - 180.0
        slip_rear = (course_val - kart_heading + 180.0) % 360.0 - 180.0
        ctx.derived_cols['Wheel Angle FL'] = wa_fl
        ctx.derived_cols['Wheel Angle FR'] = wa_fr
        ctx.derived_cols['Wheel Heading FL'] = (kart_heading + wa_fl) % 360.0
        ctx.derived_cols['Wheel Heading FR'] = (kart_heading + wa_fr) % 360.0
        ctx.derived_cols['Slip Angle Front'] = slip_front
        ctx.derived_cols['Slip Angle Rear'] = slip_rear
        written.extend([
            'Wheel Angle FL', 'Wheel Angle FR',
            'Wheel Heading FL', 'Wheel Heading FR',
            'Slip Angle Front', 'Slip Angle Rear',
        ])
    else:
        slip_rear = (course_val - kart_heading + 180.0) % 360.0 - 180.0
        ctx.derived_cols['Slip Angle Rear'] = slip_rear
        written.append('Slip Angle Rear')

    return written


def _deps_gyro_rear_slip(
    metadata: dict[str, Any], _track_info: dict[str, Any], _aux: dict[str, str]
) -> str:
    return _stable_sha256({'distance_to_rear_axle': metadata.get('distance_to_rear_axle')})


@register_calculator('gyro_rear_slip', version=1, deps_fn=_deps_gyro_rear_slip)
def _calc_gyro_rear_slip(ctx: CalculatorContext) -> list[str]:
    p = ctx.primary_cols
    quat_keys = ('Local Ori Quat X', 'Ori Quat X', 'q_x', 'Local Ori Quat W', 'Ori Quat W')
    if any(k in p or k in ctx.derived_cols for k in quat_keys):
        return []
    time_arr = p.get('Time')
    yaw_arr = p.get('Yaw Rate')
    dist_rear = ctx.metadata.get('distance_to_rear_axle')
    if time_arr is None or yaw_arr is None or dist_rear is None or len(time_arr) == 0:
        return []
    if not np.any(np.isfinite(yaw_arr)):
        return []
    if 'Slip Angle Rear' in p:
        valid_raw = int(np.sum(np.isfinite(p['Slip Angle Rear'])))
        if valid_raw > len(time_arr) * 0.5:
            return []

    raw_speed = p.get('Speed')
    speeds_ms = np.where(np.isfinite(raw_speed), raw_speed, 0.0) if raw_speed is not None else np.zeros(len(time_arr))
    course = ctx.course_deg if ctx.course_deg is not None else np.zeros(len(time_arr))
    heading, slip_rear = compute_gyro_slip_arrays(
        time_arr=time_arr,
        yaw_rate_arr=yaw_arr,
        glat_arr=p.get('GForceLat'),
        course=course,
        speeds_ms=speeds_ms,
        distance_to_rear_axle=float(dist_rear),
    )
    ctx.derived_cols['Kart Heading'] = heading
    ctx.derived_cols['Yaw'] = heading.copy()
    ctx.derived_cols['Slip Angle Rear'] = slip_rear
    return ['Kart Heading', 'Yaw', 'Slip Angle Rear']


def _deps_gyro_axle_forces(
    metadata: dict[str, Any], _track_info: dict[str, Any], _aux: dict[str, str]
) -> str:
    return _stable_sha256({'distance_to_rear_axle': metadata.get('distance_to_rear_axle')})


@register_calculator('gyro_axle_forces', version=1, deps_fn=_deps_gyro_axle_forces)
def _calc_gyro_axle_forces(ctx: CalculatorContext) -> list[str]:
    p = ctx.primary_cols
    quat_keys = ('Local Ori Quat X', 'Ori Quat X', 'q_x', 'Local Ori Quat W', 'Ori Quat W')
    if any(k in p or k in ctx.derived_cols for k in quat_keys):
        return []
    time_arr = p.get('Time')
    yaw_arr = p.get('Yaw Rate')
    if time_arr is None or yaw_arr is None or len(time_arr) == 0 or not np.any(np.isfinite(yaw_arr)):
        return []

    has_wheel_forces = False
    for wf_col in ('Lat Force FL', 'Lat Force FR'):
        if wf_col in p:
            arr = p[wf_col]
            if bool(np.any(np.isfinite(arr) & (np.abs(arr) > 1e-4))):
                has_wheel_forces = True
                break
    has_axle_forces = (
        'Lat Force Front' in p
        and int(np.sum(np.isfinite(p['Lat Force Front']))) > len(time_arr) * 0.5
    )
    if has_wheel_forces or has_axle_forces:
        return []

    raw_speed = p.get('Speed')
    speeds_ms = np.where(np.isfinite(raw_speed), raw_speed, 0.0) if raw_speed is not None else np.zeros(len(time_arr))
    dist_raw = ctx.metadata.get('distance_to_rear_axle')
    dist_val = float(dist_raw) if dist_raw is not None else None

    f_yf, f_yr, f_xf, f_xr = compute_gyro_force_arrays(
        time_arr=time_arr,
        yaw_rate_arr=yaw_arr,
        glat_arr=p.get('GForceLat'),
        glon_arr=p.get('GForceLon'),
        steer_arr=p.get('Steering Angle'),
        speeds_ms=speeds_ms,
        distance_to_rear_axle=dist_val,
    )
    ctx.derived_cols['Lat Force Front'] = f_yf
    ctx.derived_cols['Lat Force Rear'] = f_yr
    ctx.derived_cols['Long Force Front'] = f_xf
    ctx.derived_cols['Long Force Rear'] = f_xr
    return ['Lat Force Front', 'Lat Force Rear', 'Long Force Front', 'Long Force Rear']


def _deps_aux_stream_align(
    metadata: dict[str, Any], _track_info: dict[str, Any], aux_brtc_paths: dict[str, str]
) -> str:
    aux_state: dict[str, Any] = {}
    for stream_name, aux_path in sorted(aux_brtc_paths.items()):
        try:
            st = os.stat(aux_path)
            aux_state[stream_name] = [st.st_mtime_ns, st.st_size]
        except OSError:
            aux_state[stream_name] = None
    return _stable_sha256({
        'session_start_date': metadata.get('session_start_date'),
        'aux': aux_state,
    })


def _estimate_stream_dt(sorted_times: np.ndarray, default_dt: float = 0.01) -> float:
    """Estimate regular sampling step dt while ignoring large pit/disconnect gaps."""
    if len(sorted_times) <= 1:
        return default_dt
    diffs = np.diff(sorted_times)
    diffs = diffs[diffs > 1e-9]
    if diffs.size == 0:
        return default_dt
    p25 = float(np.percentile(diffs, 25))
    regular = diffs[diffs <= p25 * 4.0]
    return float(np.median(regular)) if regular.size > 0 else float(np.median(diffs))


def _build_primary_time_bins(
    p_sorted: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, float]:
    """Construct non-overlapping Voronoi bins [b_left, b_right) around sorted primary timestamps."""
    k = len(p_sorted)
    median_dt_prim = _estimate_stream_dt(p_sorted, default_dt=0.01)

    half_dt = 0.5 * median_dt_prim
    b_left = np.empty(k, dtype=np.float64)
    b_right = np.empty(k, dtype=np.float64)
    b_left[0] = p_sorted[0] - half_dt
    b_right[-1] = p_sorted[-1] + half_dt

    if k > 1:
        steps = p_sorted[1:] - p_sorted[:-1]
        midpoints = 0.5 * (p_sorted[:-1] + p_sorted[1:])
        contiguous = (steps > 0.0) & (steps <= 2.5 * median_dt_prim)
        b_right[:-1] = np.where(contiguous, midpoints, p_sorted[:-1] + half_dt)
        b_left[1:] = np.where(contiguous, midpoints, p_sorted[1:] - half_dt)

    degenerate = b_right <= b_left
    if np.any(degenerate):
        b_left[degenerate] = p_sorted[degenerate] - half_dt
        b_right[degenerate] = p_sorted[degenerate] + half_dt

    return b_left, b_right, median_dt_prim


def _align_aux_column_to_primary_bins(
    p_sorted: np.ndarray,
    b_left: np.ndarray,
    b_right: np.ndarray,
    median_dt_prim: float,
    t_sorted: np.ndarray,
    raw_vals: np.ndarray,
) -> np.ndarray:
    """Downsample high-rate aux channels via exact bin averaging; interpolate coarser aux streams."""
    k = len(p_sorted)
    aligned_sorted = np.full(k, np.nan, dtype=np.float64)
    valid_v = np.isfinite(raw_vals)
    if not np.any(valid_v):
        return aligned_sorted

    tv = t_sorted[valid_v]
    vv = raw_vals[valid_v]

    median_dt_col = _estimate_stream_dt(tv, default_dt=math.inf)

    # High-rate auxiliary stream (e.g. 500 Hz Spiker:bit -> 100 Hz primary): average all samples in each bin
    if median_dt_col <= 0.5 * median_dt_prim:
        idx_l = np.searchsorted(tv, b_left, side='left')
        idx_r = np.searchsorted(tv, b_right, side='left')
        counts = idx_r - idx_l
        has_bin_samples = counts > 0
        if np.any(has_bin_samples):
            csum = np.empty(len(vv) + 1, dtype=np.float64)
            csum[0] = 0.0
            np.cumsum(vv, dtype=np.float64, out=csum[1:])
            aligned_sorted[has_bin_samples] = (
                csum[idx_r[has_bin_samples]] - csum[idx_l[has_bin_samples]]
            ) / counts[has_bin_samples]
        return aligned_sorted

    # Lower- or equal-rate auxiliary stream: linear interpolation without bridging NaN or >0.25s gaps
    r_all = np.searchsorted(t_sorted, p_sorted, side='right')
    l_all = np.clip(r_all - 1, 0, len(t_sorted) - 1)
    r_all_clamped = np.clip(r_all, 0, len(t_sorted) - 1)
    exact_valid = (t_sorted[l_all] == p_sorted) & valid_v[l_all]
    bracket_valid = exact_valid | (valid_v[l_all] & valid_v[r_all_clamped])

    gap_threshold = max(0.25, median_dt_col * 6.0) if math.isfinite(median_dt_col) else 0.25
    in_range = (
        bracket_valid
        & (p_sorted >= float(tv[0]) - 0.05)
        & (p_sorted <= float(tv[-1]) + 0.05)
    )
    if len(tv) > 1 and np.any(in_range):
        r_idx = np.searchsorted(tv, p_sorted, side='right')
        l_idx = np.clip(r_idx - 1, 0, len(tv) - 1)
        r_clamped = np.clip(r_idx, 0, len(tv) - 1)
        span_tv = tv[r_clamped] - tv[l_idx]
        in_range = in_range & ((span_tv <= gap_threshold) | exact_valid)
    if np.any(in_range):
        aligned_sorted[in_range] = np.interp(p_sorted[in_range], tv, vv)

    return aligned_sorted


@register_calculator('aux_stream_align', version=3, deps_fn=_deps_aux_stream_align)
def _calc_aux_stream_align(ctx: CalculatorContext) -> list[str]:
    if not ctx.aux_brtc_paths:
        return []
    prim_time = ctx.primary_cols.get('Time')
    if prim_time is None or len(prim_time) == 0:
        return []

    valid_prim_mask = np.isfinite(prim_time)
    valid_prim_indices = np.flatnonzero(valid_prim_mask)
    has_valid_prim = valid_prim_indices.size > 0
    if has_valid_prim:
        p_valid = prim_time[valid_prim_indices]
        p_order = np.argsort(p_valid, kind='mergesort')
        p_sorted = p_valid[p_order]
        b_left, b_right, median_dt_prim = _build_primary_time_bins(p_sorted)
    else:
        p_order = np.empty(0, dtype=np.int64)
        p_sorted = np.empty(0, dtype=np.float64)
        b_left = np.empty(0, dtype=np.float64)
        b_right = np.empty(0, dtype=np.float64)
        median_dt_prim = 0.01

    prim_date_str = str(ctx.metadata.get('session_start_date') or '')
    prim_date: datetime.date | None = None
    if prim_date_str:
        try:
            prim_date = datetime.date.fromisoformat(prim_date_str[:10])
        except ValueError:
            prim_date = None

    written: list[str] = []
    for stream_name, aux_path in sorted(ctx.aux_brtc_paths.items()):
        if not os.path.exists(aux_path):
            continue
        try:
            aux_manifest = telemetry_brtc.read_brtc_manifest(aux_path)
            aux_cols = telemetry_brtc.read_brtc_columns(aux_path, manifest=aux_manifest)
        except Exception as e:
            logger.warning('Failed to read auxiliary stream %s (%s): %s', stream_name, aux_path, e)
            continue

        aux_time = aux_cols.get('Time')
        if aux_time is None or len(aux_time) == 0:
            continue

        day_offset_s = 0.0
        aux_date_str = str((aux_manifest.get('metadata') or {}).get('session_start_date') or '')
        if prim_date is not None and aux_date_str:
            try:
                aux_date = datetime.date.fromisoformat(aux_date_str[:10])
                day_offset_s = float((aux_date - prim_date).days * 86400)
            except ValueError:
                day_offset_s = 0.0

        valid_t_mask = np.isfinite(aux_time)
        if not np.any(valid_t_mask):
            continue
        t_src = aux_time[valid_t_mask] + day_offset_s
        order = np.argsort(t_src, kind='mergesort')
        t_sorted = t_src[order]

        for col_name in aux_manifest.get('column_order', list(aux_cols.keys())):
            if col_name == 'Time' or col_name not in aux_cols:
                continue
            raw_vals = aux_cols[col_name][valid_t_mask][order]
            out_name = (
                col_name
                if (col_name not in ctx.primary_cols and col_name not in ctx.derived_cols)
                else f'{stream_name}:{col_name}'
            )
            aligned = np.full(len(prim_time), np.nan, dtype=np.float64)
            if has_valid_prim:
                aligned_sorted = _align_aux_column_to_primary_bins(
                    p_sorted=p_sorted,
                    b_left=b_left,
                    b_right=b_right,
                    median_dt_prim=median_dt_prim,
                    t_sorted=t_sorted,
                    raw_vals=raw_vals,
                )
                aligned[valid_prim_indices[p_order]] = aligned_sorted
            ctx.derived_cols[out_name] = aligned
            written.append(out_name)

    return written


# ---------------------------------------------------------------------------
# Gaze Kinematics Calculator
# ---------------------------------------------------------------------------

_DEFAULT_CAMERA_PROJECTION = {'vfov_deg': 50.0, 'resolution_px': (1920, 1080)}

AffineXZToGPS = tuple[float, float, float, float, float, float, float, float]


def _build_local_xz_to_gps_affine(
    metadata: dict[str, Any],
    resolved_track: str,
    lat_arr: np.ndarray | None,
    lon_arr: np.ndarray | None,
    x_arr: np.ndarray | None,
    z_arr: np.ndarray | None,
) -> AffineXZToGPS | None:
    """Build affine mapping (x, z) -> (lat, lon) from TrackOrigin or least-squares fit."""
    try:
        origin = resolve_simulator_origin(metadata, resolved_track)
    except ValueError:
        origin = None

    if origin is not None:
        lat0, lon0 = origin.to_gps(0.0, 0.0)
        lat_x, lon_x = origin.to_gps(1.0, 0.0)
        lat_z, lon_z = origin.to_gps(0.0, 1.0)
        m_lat, m_lon = rt_track_data.wgs84_meters_per_degree(lat0)
        return (
            lat0,
            lat_x - lat0,
            lat_z - lat0,
            lon0,
            lon_x - lon0,
            lon_z - lon0,
            m_lat,
            m_lon,
        )

    if x_arr is None or z_arr is None or lat_arr is None or lon_arr is None:
        return None
    valid = (
        np.isfinite(x_arr)
        & np.isfinite(z_arr)
        & np.isfinite(lat_arr)
        & np.isfinite(lon_arr)
        & ~((lat_arr == 0.0) & (lon_arr == 0.0))
    )
    if int(np.count_nonzero(valid)) < 10:
        return None

    xv = x_arr[valid].astype(np.float64)
    zv = z_arr[valid].astype(np.float64)
    latv = lat_arr[valid].astype(np.float64)
    lonv = lon_arr[valid].astype(np.float64)

    mx = float(np.mean(xv))
    mz = float(np.mean(zv))
    dx = xv - mx
    dz = zv - mz
    cov_xx = float(np.mean(dx * dx))
    cov_zz = float(np.mean(dz * dz))
    cov_xz = float(np.mean(dx * dz))
    if abs(cov_xx * cov_zz - cov_xz * cov_xz) < 1.0:
        return None

    design = np.column_stack([np.ones(len(xv), dtype=np.float64), dx, dz])
    c_lat = np.linalg.lstsq(design, latv, rcond=None)[0]
    c_lon = np.linalg.lstsq(design, lonv, rcond=None)[0]
    a0 = float(c_lat[0] - c_lat[1] * mx - c_lat[2] * mz)
    b0 = float(c_lon[0] - c_lon[1] * mx - c_lon[2] * mz)
    m_lat, m_lon = rt_track_data.wgs84_meters_per_degree(float(np.median(latv)))
    return (a0, float(c_lat[1]), float(c_lat[2]), b0, float(c_lon[1]), float(c_lon[2]), m_lat, m_lon)


def _world_xz_to_gps_bearing(
    dx: np.ndarray,
    dz: np.ndarray,
    affine: AffineXZToGPS | None,
) -> np.ndarray:
    """Convert rFactor world Cartesian horizontal vectors (dx, dz) to GPS compass bearing [0, 360)."""
    if affine is not None:
        _, ax, az, _, bx, bz, m_lat, m_lon = affine
        north_m = (ax * dx + az * dz) * m_lat
        east_m = (bx * dx + bz * dz) * m_lon
    else:
        north_m = dz
        east_m = dx
    h_ok = np.hypot(east_m, north_m) > 1e-9
    return np.where(h_ok, np.degrees(np.arctan2(east_m, north_m)) % 360.0, np.nan)


def reconstruct_gaze_arrays(
    qx: np.ndarray,
    qy: np.ndarray,
    qz: np.ndarray,
    qw: np.ndarray,
    gaze_u: np.ndarray,
    gaze_v: np.ndarray,
    camera_projection: dict[str, Any] | None = None,
    ref_heading_deg: np.ndarray | None = None,
) -> dict[str, np.ndarray]:
    """Reconstruct derived gaze kinematics from geodetic NED + FRD camera quaternion and 2D gaze UV."""
    n = len(qx)

    def _nan_arr() -> np.ndarray:
        return np.full(n, np.nan, dtype=np.float64)

    gaze_heading = _nan_arr()
    gaze_yaw_offset = _nan_arr()
    gaze_pitch = _nan_arr()

    proj = telemetry_brtc.normalize_camera_projection(camera_projection) or dict(_DEFAULT_CAMERA_PROJECTION)
    vfov_deg = float(proj['vfov_deg'])
    res_w, res_h = proj['resolution_px']
    tan_half_vfov = math.tan(0.5 * math.radians(vfov_deg))
    tan_half_hfov = tan_half_vfov * (float(res_w) / float(res_h))

    valid = (
        np.isfinite(qx)
        & np.isfinite(qy)
        & np.isfinite(qz)
        & np.isfinite(qw)
        & np.isfinite(gaze_u)
        & np.isfinite(gaze_v)
    )
    q_norm = np.sqrt(
        np.where(valid, qx * qx + qy * qy + qz * qz + qw * qw, 1.0)
    )
    valid &= q_norm > 1e-6
    if not np.any(valid):
        return {
            'Gaze Heading': gaze_heading,
            'Gaze Yaw Offset': gaze_yaw_offset,
            'Gaze Pitch': gaze_pitch,
        }

    # Canonical camera-local FRD unit ray: +x Forward, +y Right, +z Down
    # Normalized display UV: (0,0) top-left -> (1,1) bottom-right
    lx = np.ones_like(gaze_u[valid], dtype=np.float64)
    ly = (2.0 * gaze_u[valid] - 1.0) * tan_half_hfov
    lz = (2.0 * gaze_v[valid] - 1.0) * tan_half_vfov
    l_norm = np.sqrt(lx * lx + ly * ly + lz * lz)
    lx /= l_norm
    ly /= l_norm
    lz /= l_norm

    iqx = qx[valid] / q_norm[valid]
    iqy = qy[valid] / q_norm[valid]
    iqz = qz[valid] / q_norm[valid]
    iqw = qw[valid] / q_norm[valid]

    # Active rotation R(q) * v_frd -> v_ned (North, East, Down)
    dnorth = (
        (1.0 - 2.0 * (iqy * iqy + iqz * iqz)) * lx
        + 2.0 * (iqx * iqy - iqw * iqz) * ly
        + 2.0 * (iqx * iqz + iqw * iqy) * lz
    )
    deast = (
        2.0 * (iqx * iqy + iqw * iqz) * lx
        + (1.0 - 2.0 * (iqx * iqx + iqz * iqz)) * ly
        + 2.0 * (iqy * iqz - iqw * iqx) * lz
    )
    ddown = (
        2.0 * (iqx * iqz - iqw * iqy) * lx
        + 2.0 * (iqy * iqz + iqw * iqx) * ly
        + (1.0 - 2.0 * (iqx * iqx + iqy * iqy)) * lz
    )

    horiz = np.hypot(deast, dnorth)
    hdg_valid = np.where(horiz > 1e-9, np.degrees(np.arctan2(deast, dnorth)) % 360.0, np.nan)
    gaze_heading[valid] = hdg_valid
    gaze_pitch[valid] = np.degrees(np.arcsin(np.clip(-ddown, -1.0, 1.0)))

    if ref_heading_deg is not None:
        ref_v = ref_heading_deg[valid]
        ref_ok = np.isfinite(ref_v) & np.isfinite(hdg_valid)
        yaw_out = np.full(len(hdg_valid), np.nan, dtype=np.float64)
        yaw_out[ref_ok] = (hdg_valid[ref_ok] - ref_v[ref_ok] + 180.0) % 360.0 - 180.0
        gaze_yaw_offset[valid] = yaw_out

    return {
        'Gaze Heading': gaze_heading,
        'Gaze Yaw Offset': gaze_yaw_offset,
        'Gaze Pitch': gaze_pitch,
    }


def _deps_gaze_kinematics(
    metadata: dict[str, Any], track_info: dict[str, Any], aux_brtc_paths: dict[str, str]
) -> str:
    return _stable_sha256({
        'sim_deps': _deps_sim_local_to_gps(metadata, track_info, aux_brtc_paths),
        'aux_deps': _deps_aux_stream_align(metadata, track_info, aux_brtc_paths),
        'camera_projection': metadata.get('camera_projection'),
    })


@register_calculator('gaze_kinematics', version=4, deps_fn=_deps_gaze_kinematics)
def _calc_gaze_kinematics(ctx: CalculatorContext) -> list[str]:
    p = ctx.primary_cols
    d = ctx.derived_cols

    def _get_geo(name: str) -> np.ndarray | None:
        return d[name] if name in d else p.get(name)

    def _get_aux(name: str, aux_prefix: str) -> np.ndarray | None:
        if name in p:
            return p[name]
        if f'{aux_prefix}:{name}' in d:
            return d[f'{aux_prefix}:{name}']
        return d.get(name)

    qx = _get_geo('Cam Quat X')
    qy = _get_geo('Cam Quat Y')
    qz = _get_geo('Cam Quat Z')
    qw = _get_geo('Cam Quat W')
    gaze_u = _get_aux('Gaze X', 'tobii_gaze')
    gaze_v = _get_aux('Gaze Y', 'tobii_gaze')

    if any(arr is None for arr in (qx, qy, qz, qw, gaze_u, gaze_v)):
        return []
    assert qx is not None and qy is not None and qz is not None and qw is not None
    assert gaze_u is not None and gaze_v is not None

    ref_heading: np.ndarray | None = ctx.course_deg
    kart_hdg = d.get('Kart Heading')
    if kart_hdg is not None:
        ref_heading = (
            np.where(np.isfinite(kart_hdg), kart_hdg, ctx.course_deg)
            if ctx.course_deg is not None
            else kart_hdg
        )
    else:
        oq_x = _get_geo('Ori Quat X')
        oq_y = _get_geo('Ori Quat Y')
        oq_z = _get_geo('Ori Quat Z')
        oq_w = _get_geo('Ori Quat W')
        if oq_x is not None and oq_y is not None and oq_z is not None and oq_w is not None:
            quat_kh = _ned_quat_to_heading_deg(oq_x, oq_y, oq_z, oq_w)
            ref_heading = (
                np.where(np.isfinite(quat_kh), quat_kh, ctx.course_deg)
                if ctx.course_deg is not None
                else quat_kh
            )

    out = reconstruct_gaze_arrays(
        qx=qx,
        qy=qy,
        qz=qz,
        qw=qw,
        gaze_u=gaze_u,
        gaze_v=gaze_v,
        camera_projection=ctx.metadata.get('camera_projection'),
        ref_heading_deg=ref_heading,
    )
    written: list[str] = []
    for col_name, col_arr in out.items():
        if np.any(np.isfinite(col_arr)):
            ctx.derived_cols[col_name] = col_arr
            written.append(col_name)
    return written


# ---------------------------------------------------------------------------
# Execution & Staleness Verification
# ---------------------------------------------------------------------------

def expected_calculator_provenance(
    metadata: dict[str, Any],
    track_info: dict[str, Any] | None,
    aux_brtc_paths: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute the expected {calc_name: {version, deps_hash}} dictionary for current inputs."""
    t_info = track_info or {}
    aux_map = aux_brtc_paths or {}
    out: dict[str, dict[str, Any]] = {}
    for calc in CALCULATOR_REGISTRY:
        out[calc.name] = {
            'version': calc.version,
            'deps_hash': calc.deps_fn(metadata, t_info, aux_map),
        }
    return out


def is_derived_manifest_fresh(
    derived_manifest: dict[str, Any],
    primary_row_count: int,
    metadata: dict[str, Any],
    track_info: dict[str, Any] | None,
    aux_brtc_paths: dict[str, str] | None = None,
) -> bool:
    """Return True if .derived.brtc matches primary row count and all calculator versions + hashes."""
    if int(derived_manifest.get('row_count', -1)) != int(primary_row_count):
        return False
    recorded = derived_manifest.get('calculators')
    if not isinstance(recorded, dict):
        return False
    aux_map = aux_brtc_paths or {}
    expected = expected_calculator_provenance(metadata, track_info, aux_map)
    has_aux = bool(aux_map)
    for name, exp_info in expected.items():
        rec_info = recorded.get(name)
        if not isinstance(rec_info, dict):
            if (
                name == 'gaze_kinematics'
                and 'tobii_gaze' not in aux_map
                and metadata.get('camera_projection') is None
            ):
                continue
            return False
        if rec_info.get('deps_hash') != exp_info['deps_hash']:
            return False
        if rec_info.get('version') != exp_info['version']:
            if name == 'aux_stream_align' and not has_aux and not (rec_info.get('columns') or []):
                continue
            return False
    return True


def compute_derived_columns_and_laps(
    primary_cols: dict[str, np.ndarray],
    metadata: dict[str, Any],
    track_info: dict[str, Any] | None = None,
    aux_brtc_paths: dict[str, str] | None = None,
) -> tuple[dict[str, np.ndarray], list[str], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Run all registered calculators and return (derived_cols, column_order, laps, provenance)."""
    t_info = track_info or {}
    aux_map = aux_brtc_paths or {}
    ctx = CalculatorContext(
        primary_cols=primary_cols,
        derived_cols={},
        metadata=metadata,
        track_info=t_info,
        aux_brtc_paths=aux_map,
        laps=[],
    )
    col_order: list[str] = []
    provenance: dict[str, dict[str, Any]] = {}
    for calc in CALCULATOR_REGISTRY:
        written = calc.compute_fn(ctx)
        for col in written:
            if col not in col_order:
                col_order.append(col)
        provenance[calc.name] = {
            'version': calc.version,
            'deps_hash': calc.deps_fn(metadata, t_info, aux_map),
            'columns': written,
        }
    return ctx.derived_cols, col_order, ctx.laps, provenance
