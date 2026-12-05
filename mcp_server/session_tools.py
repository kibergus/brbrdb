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

from __future__ import annotations
import base64
import binascii
from collections.abc import Callable
import datetime
import hashlib
import hmac
import io
import json
import os
import re
import time
from typing import Any, cast
from flask import has_request_context, request
import numpy as np
import auth
from database import config, db
import location_handlers
from mcp_server import image_tools
import telemetry_brtc
import telemetry_store

NPZ_SCHEMA = 'brbr.telemetry_npz.v1'
DEFAULT_NPZ_TTL_S = 1800
FLOAT64_CHANNELS = {'time', 'latitude', 'longitude', 'lat', 'lon'}
_VALID_HOST_RE = re.compile(r'^(?:[A-Za-z0-9._-]+|\[[0-9A-Fa-f:]+\])(?::\d{1,5})?$')
PYTHON_LOAD_EXAMPLE = (
    "import urllib.request, numpy as np\n"
    "req = urllib.request.Request(npz_url, headers={'User-Agent': 'brbrtelemetry/1.0'})\n"
    "with urllib.request.urlopen(req) as r, open('/tmp/telemetry.npz', 'wb') as f:\n"
    "    f.write(r.read())\n"
    "d = np.load('/tmp/telemetry.npz', allow_pickle=False)"
)


def read_telemetry_header(csv_path: str) -> tuple[list[str], str | None]:
    """Fast header parser to extract available columns and driver name without reading data rows."""
    tel_dir = os.path.dirname(csv_path)
    stem = telemetry_store.strip_telemetry_suffix(os.path.basename(csv_path))
    return telemetry_store.read_session_header(tel_dir, stem)


def _stem_matches_session(stem: str, session_id: str) -> bool:
    """Return True when telemetry driver stem belongs to session_id without substring collisions."""
    clean_sid = session_id[:-4] if session_id.endswith('.csv') else session_id
    return bool(clean_sid) and (
        stem == clean_sid or stem.startswith(f'{clean_sid}_') or stem.startswith(f'{clean_sid}.')
    )


def collect_session_telemetry_channels_and_drivers(
    tel_dir: str,
    session_id: str,
    drivers: list[str],
    driver_filter: str | None = None,
    driver_predicate: Callable[[str | None], bool] | None = None,
) -> tuple[list[str], list[str]]:
    """Collect union of active telemetry channels and discovered driver names for a session."""
    telemetry_channels: list[str] = []
    seen_channels: set[str] = set()
    # Record and Time are reserved: get_telemetry_data always returns Time and never Record.
    skip = {'record', 'time'}
    updated_drivers = [d for d in drivers if driver_predicate(d)] if driver_predicate else list(drivers)
    target_drv = driver_filter.strip().lower() if driver_filter else None

    if tel_dir and os.path.exists(tel_dir):
        for stem in telemetry_store.list_driver_stems(tel_dir):
            if _stem_matches_session(stem, session_id):
                cols, tel_driver = telemetry_store.read_session_header(tel_dir, stem)
                if driver_predicate and not driver_predicate(tel_driver):
                    continue
                if tel_driver and tel_driver not in updated_drivers:
                    updated_drivers.append(tel_driver)

                if target_drv and tel_driver and tel_driver.strip().lower() != target_drv:
                    continue

                for c in cols:
                    if c.lower() not in skip and c not in seen_channels:
                        seen_channels.add(c)
                        telemetry_channels.append(c)

    return telemetry_channels, updated_drivers


def _aux_stream_sample_rate_hz(aux_path: str, aux_manifest: dict[str, Any]) -> float | None:
    """Resolve native sample rate (Hz) from an auxiliary .brtc manifest or its Time column."""
    cached = aux_manifest.get('sample_rate_hz')
    if isinstance(cached, (int, float)) and not isinstance(cached, bool) and cached > 0:
        return round(float(cached), 2)
    try:
        cols = telemetry_brtc.read_brtc_columns(aux_path, channel_names=['Time'], manifest=aux_manifest)
        t_arr = cols.get('Time')
        if t_arr is not None:
            return telemetry_brtc.estimate_sample_rate_hz(t_arr)
    except Exception:
        pass
    return None


def collect_session_aux_streams(
    tel_dir: str,
    session_id: str,
    driver_filter: str | None = None,
    driver_predicate: Callable[[str | None], bool] | None = None,
) -> dict[str, dict[str, Any]]:
    """Collect auxiliary stream descriptors (channels, sample_rate_hz, row_count) for a session."""
    aux_streams: dict[str, dict[str, Any]] = {}
    if not tel_dir or not os.path.exists(tel_dir) or not session_id:
        return aux_streams

    target_drv = driver_filter.strip().lower() if driver_filter else None
    skip_cols = {'record', 'time', 'lap', 'lap distance', 'lap distance (m)', 'lapdistance'}

    for stem in telemetry_store.list_driver_stems(tel_dir):
        if not _stem_matches_session(stem, session_id):
            continue
        if target_drv or driver_predicate:
            tel_driver = telemetry_store.extract_driver_name(tel_dir, stem)
            if driver_predicate and not driver_predicate(tel_driver):
                continue
            if target_drv and tel_driver and tel_driver.strip().lower() != target_drv:
                continue

        avail_aux_map = dict(telemetry_store.list_aux_brtc_files(tel_dir, stem))
        brtc_pair = telemetry_store.ensure_readable_brtc(tel_dir, stem)
        if brtc_pair is not None:
            prim_dir = os.path.dirname(brtc_pair[0])
            if os.path.realpath(prim_dir) != os.path.realpath(tel_dir):
                avail_aux_map.update(telemetry_store.list_aux_brtc_files(prim_dir, stem))

        for stream_name, aux_path in sorted(avail_aux_map.items()):
            if not aux_path or not os.path.exists(aux_path):
                continue
            try:
                aux_manifest = telemetry_brtc.read_brtc_manifest(aux_path)
            except Exception:
                continue
            aux_cols_meta = aux_manifest.get('columns') or {}
            aux_col_order = [
                str(c) for c in aux_manifest.get('column_order', list(aux_cols_meta.keys()))
                if c in aux_cols_meta
            ]
            channels: list[str] = []
            for col_h in aux_col_order:
                if col_h.lower() in skip_cols:
                    continue
                col_entry = aux_cols_meta.get(col_h)
                if isinstance(col_entry, dict) and not col_entry.get('has_data', True):
                    continue
                channels.append(col_h)

            if not channels:
                continue

            sr_hz = _aux_stream_sample_rate_hz(aux_path, aux_manifest)
            row_count = int(aux_manifest.get('row_count') or 0)

            existing = aux_streams.get(stream_name)
            if existing is None:
                info: dict[str, Any] = {
                    'channels': channels,
                    'row_count': row_count,
                }
                if sr_hz is not None:
                    info['sample_rate_hz'] = sr_hz
                aux_streams[stream_name] = info
            else:
                for ch in channels:
                    if ch not in existing['channels']:
                        existing['channels'].append(ch)
                if row_count > existing.get('row_count', 0):
                    existing['row_count'] = row_count
                if 'sample_rate_hz' not in existing and sr_hz is not None:
                    existing['sample_rate_hz'] = sr_hz

    return aux_streams


def resolve_session_camera_projection(
    s: Any,
    tel_dir: str,
    driver_filter: str | None = None,
    driver_predicate: Callable[[str | None], bool] | None = None,
) -> dict[str, Any] | None:
    """Resolve camera_projection metadata from DB record or telemetry session files."""
    cam_proj = telemetry_brtc.normalize_camera_projection(getattr(s, 'camera_projection', None))
    if cam_proj is not None:
        return cam_proj
    session_id = str(getattr(s, 'session_id', '') or '')
    target_drv = driver_filter.strip().lower() if driver_filter else None
    if tel_dir and os.path.exists(tel_dir) and session_id:
        for stem in telemetry_store.list_driver_stems(tel_dir):
            if _stem_matches_session(stem, session_id):
                if target_drv or driver_predicate:
                    tel_driver = telemetry_store.extract_driver_name(tel_dir, stem)
                    if driver_predicate and not driver_predicate(tel_driver):
                        continue
                    if target_drv and tel_driver and tel_driver.strip().lower() != target_drv:
                        continue
                proj = telemetry_store.extract_camera_projection(tel_dir, stem)
                if proj is not None:
                    return proj
    return None


def list_sessions_impl(
    track: str | None = None,
    date: str | None = None,
    driver_name: str | None = None,
    league: str | None = None,
    class_name: str | None = None
) -> list[dict[str, Any]]:
    """
    List recorded sessions matching a set of optional filters.

    Parameters:
    - track: Track name, e.g. "Lydd" or "Lydd Karting 2026"
    - date: ISO date "2026-07-12" — omit to list all
    - driver_name: Filter by driver name
    - league: e.g. "kartsim"
    - class_name: e.g. "iame_waterswift_restricted_cadet_uk"

    Returns array of session descriptors.
    """
    acl = auth.get_current_acl() if has_request_context() else None
    if acl is not None and not auth.can_see_telemetry(acl):
        return []

    raw_sessions = db.find_sessions(
        leagues=league,
        classes=class_name,
        date=date,
        track=track,
        driver_names=driver_name
    )

    results = []
    for s in raw_sessions:
        driver_predicate: Callable[[str | None], bool] | None = None
        if acl is not None:
            if not auth.can_see_telemetry(acl, league=s.league):
                continue

            def _driver_allowed(
                drv: str | None,
                _lg: str = s.league,
                _acl: dict[str, Any] = acl,
            ) -> bool:
                return auth.can_see_telemetry(_acl, league=_lg, driver=drv if drv else '__unknown__')

            driver_predicate = _driver_allowed

        drivers = db.get_session_drivers(s.session_id, s.meeting_folder)
        orig_drivers = list(drivers)
        tel_dir = os.path.join(s.meeting_dir, 'telemetry') if s.meeting_dir else ''
        telemetry_channels, drivers = collect_session_telemetry_channels_and_drivers(
            tel_dir=tel_dir,
            session_id=s.session_id,
            drivers=drivers,
            driver_filter=driver_name,
            driver_predicate=driver_predicate,
        )
        if driver_predicate is not None and not drivers and (orig_drivers or not driver_predicate(None)):
            continue
        cam_proj = resolve_session_camera_projection(
            s, tel_dir, driver_filter=driver_name, driver_predicate=driver_predicate
        )
        aux_streams = collect_session_aux_streams(
            tel_dir=tel_dir,
            session_id=s.session_id,
            driver_filter=driver_name,
            driver_predicate=driver_predicate,
        )

        entry: dict[str, Any] = {
            'session_id': s.session_id,
            'date': s.date,
            'track': s.track_name,
            'league': s.league,
            'class_name': s.class_name[0] if s.class_name else '',
            'session_type': s.short_name or s.session_name,
            'driver_names': drivers,
            'telemetry_channels': telemetry_channels,
        }
        if aux_streams:
            entry['aux_streams'] = aux_streams
        if cam_proj is not None:
            entry['camera_projection'] = cam_proj
        results.append(entry)

    return results


def _interpolate_primary_lap_and_dist_to_aux(
    aux_time: np.ndarray,
    prim_time: np.ndarray,
    prim_lap: np.ndarray | None,
    prim_dist: np.ndarray | None,
) -> tuple[np.ndarray | None, np.ndarray | None]:
    """Interpolate primary Lap (previous/nearest sample) and Lap Distance (linear within same lap) onto aux_time."""
    valid_p = np.isfinite(prim_time)
    if not np.any(valid_p) or aux_time.size == 0:
        out_lap = np.full(aux_time.shape, np.nan, dtype=np.float64) if prim_lap is not None else None
        out_dist = np.full(aux_time.shape, np.nan, dtype=np.float64) if prim_dist is not None else None
        return out_lap, out_dist

    p_idx = np.flatnonzero(valid_p)
    p_t_raw = prim_time[p_idx]
    p_order = np.argsort(p_t_raw, kind='mergesort')
    p_t = p_t_raw[p_order]
    n_p = int(p_t.size)

    valid_aux = (
        np.isfinite(aux_time)
        & (aux_time >= float(p_t[0]) - 0.05)
        & (aux_time <= float(p_t[-1]) + 0.05)
    )

    idx_right = np.searchsorted(p_t, np.nan_to_num(aux_time, nan=0.0), side='right')
    idx_prev = np.clip(idx_right - 1, 0, n_p - 1)
    idx_next = np.clip(idx_right, 0, n_p - 1)

    out_lap_arr: np.ndarray | None = None
    p_lap_sorted: np.ndarray | None = None
    if prim_lap is not None:
        p_lap_sorted = prim_lap[p_idx][p_order]
        out_lap_arr = np.full(aux_time.shape, np.nan, dtype=np.float64)
        out_lap_arr[valid_aux] = p_lap_sorted[idx_prev[valid_aux]]

    out_dist_arr: np.ndarray | None = None
    if prim_dist is not None:
        p_dist_sorted = prim_dist[p_idx][p_order]
        out_dist_arr = np.full(aux_time.shape, np.nan, dtype=np.float64)
        if np.any(valid_aux):
            ip = idx_prev[valid_aux]
            inext = idx_next[valid_aux]
            t_cur = aux_time[valid_aux]
            t0 = p_t[ip]
            t1 = p_t[inext]
            d0 = p_dist_sorted[ip]
            d1 = p_dist_sorted[inext]
            dt = t1 - t0

            same_lap = np.ones(ip.shape, dtype=bool)
            if p_lap_sorted is not None:
                l0 = p_lap_sorted[ip]
                l1 = p_lap_sorted[inext]
                same_lap = np.isfinite(l0) & np.isfinite(l1) & (np.round(l0) == np.round(l1))

            can_lerp = (
                same_lap
                & (dt > 1e-9)
                & (dt <= 2.0)
                & np.isfinite(d0)
                & np.isfinite(d1)
                & (d1 >= d0 - 1.0)
            )
            alpha = np.zeros(ip.shape, dtype=np.float64)
            alpha[can_lerp] = np.clip((t_cur[can_lerp] - t0[can_lerp]) / dt[can_lerp], 0.0, 1.0)
            interp_vals = np.where(can_lerp, d0 + alpha * (d1 - d0), d0)
            out_dist_arr[valid_aux] = interp_vals

    return out_lap_arr, out_dist_arr


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _b64url_decode(text: str) -> bytes:
    pad = '=' * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + pad).encode('ascii'))


def _get_hmac_secret() -> bytes:
    """Resolve deterministic server HMAC key without exposing user API keys."""
    env_secret = os.environ.get('BRBRDB_HMAC_SECRET') or os.environ.get('SECRET_KEY')
    if env_secret:
        raw = env_secret.encode('utf-8')
    else:
        cfg_secret = config.get('hmac_secret') or config.get('secret_key')
        if cfg_secret and cfg_secret != 'dev_secret_key':
            raw = str(cfg_secret).encode('utf-8')
        else:
            db_cfg = json.dumps(config.get('database') or {}, sort_keys=True)
            raw = f"{cfg_secret or 'dev_secret_key'}:{db_cfg}".encode('utf-8')
    return hmac.new(b'brbr.telemetry_npz.v1', raw, hashlib.sha256).digest()


def create_npz_token(
    payload_core: dict[str, Any],
    ttl_s: int = DEFAULT_NPZ_TTL_S,
    now: float | None = None,
) -> tuple[str, str]:
    """Create a self-authenticating HMAC-SHA256 token and deterministic ETag hash."""
    canonical_core = json.dumps(
        payload_core, separators=(',', ':'), sort_keys=True, ensure_ascii=False
    ).encode('utf-8')
    etag = hashlib.sha256(canonical_core).hexdigest()
    exp = int((time.time() if now is None else now) + ttl_s)
    full_payload = dict(payload_core)
    full_payload['exp'] = exp
    payload_bytes = json.dumps(
        full_payload, separators=(',', ':'), sort_keys=True, ensure_ascii=False
    ).encode('utf-8')
    payload_b64 = _b64url_encode(payload_bytes)
    sig = hmac.new(_get_hmac_secret(), payload_b64.encode('ascii'), hashlib.sha256).digest()
    sig_b64 = _b64url_encode(sig)
    return f'{payload_b64}.{sig_b64}', etag


def verify_npz_token(token: str, now: float | None = None) -> tuple[dict[str, Any], str]:
    """Verify HMAC signature and expiration on a telemetry .npz token."""
    if not token or not isinstance(token, str) or token.count('.') != 1:
        raise PermissionError('Invalid token format.')
    payload_b64, sig_b64 = token.split('.', 1)
    if not payload_b64 or not sig_b64:
        raise PermissionError('Invalid token format.')

    expected_sig = hmac.new(_get_hmac_secret(), payload_b64.encode('ascii'), hashlib.sha256).digest()
    expected_sig_b64 = _b64url_encode(expected_sig)
    if not hmac.compare_digest(expected_sig_b64, sig_b64):
        raise PermissionError('Invalid token signature.')

    try:
        payload_raw = _b64url_decode(payload_b64)
    except (ValueError, binascii.Error, UnicodeEncodeError) as exc:
        raise PermissionError('Invalid token encoding.') from exc

    try:
        payload = json.loads(payload_raw.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PermissionError('Invalid token payload.') from exc

    if not isinstance(payload, dict) or payload.get('v') != 1:
        raise PermissionError('Unsupported token version.')
    exp = payload.get('exp')
    if not isinstance(exp, (int, float)) or isinstance(exp, bool):
        raise PermissionError('Missing token expiration.')
    current_ts = time.time() if now is None else now
    if current_ts > float(exp):
        raise PermissionError('Token has expired.')

    payload_core = {k: v for k, v in payload.items() if k != 'exp'}
    canonical_core = json.dumps(
        payload_core, separators=(',', ':'), sort_keys=True, ensure_ascii=False
    ).encode('utf-8')
    etag = hashlib.sha256(canonical_core).hexdigest()
    return payload, etag


def resolve_public_base_url() -> str:
    """Resolve external origin for npz_url from env var or validated request headers."""
    env_base = os.environ.get('BRBRDB_PUBLIC_BASE_URL')
    if env_base and env_base.strip():
        return env_base.strip().rstrip('/')
    if has_request_context():
        raw_fwd_proto = (request.headers.get('X-Forwarded-Proto') or '').split(',')[0].strip().lower()
        req_scheme = (request.scheme or 'https').lower()
        proto = raw_fwd_proto if raw_fwd_proto in ('http', 'https') else (
            req_scheme if req_scheme in ('http', 'https') else 'https'
        )
        raw_fwd_host = (request.headers.get('X-Forwarded-Host') or '').split(',')[0].strip()
        raw_req_host = (request.headers.get('Host') or request.host or '').strip()
        if raw_fwd_host and _VALID_HOST_RE.fullmatch(raw_fwd_host):
            return f'{proto}://{raw_fwd_host}'.rstrip('/')
        if raw_req_host and _VALID_HOST_RE.fullmatch(raw_req_host):
            return f'{proto}://{raw_req_host}'.rstrip('/')
    return 'https://brbrdb.brbrkitten.com'


def pack_telemetry_npz(meta: dict[str, Any], columns_data: dict[str, Any]) -> bytes:
    """Pack telemetry metadata and typed column arrays into a pickle-free compressed .npz archive."""
    arrays: dict[str, np.ndarray] = {
        '__meta__': np.array(json.dumps(meta, ensure_ascii=False), dtype='U'),
    }
    for col_name, values in columns_data.items():
        key_lower = col_name.lower()
        if col_name == 'Lap':
            if isinstance(values, np.ndarray) and np.issubdtype(values.dtype, np.integer):
                arrays[col_name] = values.astype(np.int16, copy=False)
            elif isinstance(values, np.ndarray):
                f_vals = values.astype(np.float64, copy=False)
                finite = np.isfinite(f_vals)
                out_lap = np.full(f_vals.shape, -1, dtype=np.int16)
                if np.any(finite):
                    out_lap[finite] = np.rint(f_vals[finite]).astype(np.int16)
                arrays[col_name] = out_lap
            else:
                arrays[col_name] = np.asarray(
                    [
                        -1
                        if (v is None or isinstance(v, bool) or not np.isfinite(float(v)))
                        else int(round(float(v)))
                        for v in values
                    ],
                    dtype=np.int16,
                )
        elif key_lower in FLOAT64_CHANNELS:
            if isinstance(values, np.ndarray):
                arr64 = values.astype(np.float64, copy=False)
            else:
                arr64 = np.asarray([np.nan if v is None else v for v in values], dtype=np.float64)
            arrays[col_name] = np.where(np.isfinite(arr64), arr64, np.nan).astype(np.float64, copy=False)
        else:
            if isinstance(values, np.ndarray):
                arr_f = values.astype(np.float64, copy=False)
            else:
                arr_f = np.asarray([np.nan if v is None else v for v in values], dtype=np.float64)
            arrays[col_name] = np.where(np.isfinite(arr_f), arr_f, np.nan).astype(np.float32)

    buf = io.BytesIO()
    cast(Any, np.savez_compressed)(buf, allow_pickle=False, **arrays)
    return buf.getvalue()


def _prepare_telemetry_slice(
    session_id: str,
    track: str,
    date: str,
    channels: list[str] | None = None,
    driver_name: str | None = None,
    laps: list[int] | None = None,
    start_m: float | None = None,
    end_m: float | None = None,
    raw_aux_stream: str | None = None,
    load_data_columns: bool = False,
    enforce_request_acl: bool = True,
) -> tuple[dict[str, Any], dict[str, np.ndarray]]:
    """Validate and slice telemetry metadata (and optionally numeric column arrays)."""
    if start_m is not None and end_m is not None and start_m >= end_m:
        raise ValueError("start_m must be strictly less than end_m")
    if laps is not None and len(laps) == 0:
        raise ValueError("laps parameter cannot be empty when provided")

    norm_aux_stream: str | None = None
    if raw_aux_stream is not None and raw_aux_stream.strip() != '':
        norm_aux_stream = telemetry_store.normalize_stream_name(raw_aux_stream)

    csv_path = image_tools.find_telemetry_csv(
        session_id=session_id,
        track=track,
        date=date,
        driver_name=driver_name,
        enforce_request_acl=enforce_request_acl,
    )
    tel_dir = os.path.dirname(csv_path)
    stem = telemetry_store.strip_telemetry_suffix(os.path.basename(csv_path))

    raw_sessions = db.find_sessions(date=date, track=track, session_id=session_id)
    s0 = raw_sessions[0] if raw_sessions else None

    avail_cols, resolved_driver = telemetry_store.read_session_header(tel_dir, stem)
    if not avail_cols:
        raise ValueError(f"No telemetry columns found for session_id={session_id!r}")

    if enforce_request_acl and has_request_context():
        acl = auth.get_current_acl()
        league_id = s0.league if s0 is not None else None
        if not auth.can_see_telemetry(acl, league=league_id, driver=resolved_driver or driver_name):
            raise PermissionError("Access to the telemetry data is restricted.")

    dist_col: str | None = None
    for cand in ('Lap Distance (m)', 'Lap Distance', 'LapDistance'):
        for col_h in avail_cols:
            if col_h == cand or col_h.lower() == cand.lower():
                dist_col = col_h
                break
        if dist_col:
            break

    has_lap_col = any(c.lower() == 'lap' for c in avail_cols)
    lap_col_actual = next((c for c in avail_cols if c.lower() == 'lap'), None)

    track_info = db.get_track(s0.track_name if s0 is not None else track) or {}

    raw_to_norm: dict[int, int] = {}
    norm_to_raw: dict[int, int] = {}
    if has_lap_col:
        parsed_laps, _, _ = telemetry_store.load_session_laps_and_columns(
            tel_dir, stem, track_data=track_info
        )
        if s0 is not None and parsed_laps:
            df_official = db.load(
                leagues=s0.league, classes=s0.class_name, date=s0.date, track=s0.track_name
            )
            location_handlers._override_with_official_laps(
                parsed_laps, df_official, s0.session_id, resolved_driver
            )
        for plap in parsed_laps:
            n_num = int(plap['lap_num'])
            r_num = int(plap.get('raw_lap_num', n_num))
            raw_to_norm[r_num] = n_num
            norm_to_raw[n_num] = r_num

    if norm_aux_stream is not None:
        brtc_pair = telemetry_store.ensure_readable_brtc(tel_dir, stem, track_info=track_info)
        avail_aux_map = dict(telemetry_store.list_aux_brtc_files(tel_dir, stem))
        if brtc_pair is not None:
            prim_dir = os.path.dirname(brtc_pair[0])
            if os.path.realpath(prim_dir) != os.path.realpath(tel_dir):
                avail_aux_map.update(telemetry_store.list_aux_brtc_files(prim_dir, stem))

        aux_path = avail_aux_map.get(norm_aux_stream)
        if not aux_path or not os.path.exists(aux_path):
            avail_names = sorted(avail_aux_map.keys())
            raise ValueError(
                f"Auxiliary stream {norm_aux_stream!r} not found for session_id={session_id!r}. "
                f"Available aux streams: {avail_names}"
            )

        aux_manifest = telemetry_brtc.read_brtc_manifest(aux_path)
        aux_cols_meta = aux_manifest.get('columns') or {}
        aux_col_order = [
            str(c) for c in aux_manifest.get('column_order', list(aux_cols_meta.keys()))
            if c in aux_cols_meta
        ]
        aux_reserved_lower = {'record', 'time'}
        if lap_col_actual:
            aux_reserved_lower.add('lap')
        if dist_col:
            aux_reserved_lower.update({'lap distance', 'lap distance (m)', 'lapdistance'})

        aux_selected_pairs: list[tuple[str, str]] = []
        seen_aux_out: set[str] = set()
        prefix_lower = f"{norm_aux_stream}:"
        if channels is None:
            all_aux_skip = {'record', 'time', 'lap', 'lap distance', 'lap distance (m)', 'lapdistance'}
            for col_h in aux_col_order:
                if col_h.lower() in all_aux_skip:
                    continue
                col_entry = aux_cols_meta.get(col_h)
                if isinstance(col_entry, dict) and not col_entry.get('has_data', True):
                    continue
                if col_h not in seen_aux_out:
                    seen_aux_out.add(col_h)
                    aux_selected_pairs.append((col_h, col_h))
        else:
            for ch in channels:
                ch_clean = ch[len(prefix_lower):] if ch.lower().startswith(prefix_lower) else ch
                if ch_clean.lower() in aux_reserved_lower:
                    continue
                matched = next(
                    (h for h in aux_col_order if h == ch_clean or h.lower() == ch_clean.lower()),
                    None,
                )
                if matched is None:
                    raise ValueError(
                        f"Channel {ch!r} not found in auxiliary stream {norm_aux_stream!r} columns: {aux_col_order}"
                    )
                if matched.lower() in aux_reserved_lower:
                    continue
                if matched not in seen_aux_out:
                    seen_aux_out.add(matched)
                    aux_selected_pairs.append((matched, matched))

        aux_needed = ['Time']
        if load_data_columns:
            for _, src_col in aux_selected_pairs:
                if src_col not in aux_needed:
                    aux_needed.append(src_col)
        aux_arrays = telemetry_brtc.read_brtc_columns(aux_path, channel_names=aux_needed, manifest=aux_manifest)
        aux_time_raw = aux_arrays.get('Time')
        if aux_time_raw is None:
            raise ValueError(f"Time column missing in auxiliary stream {norm_aux_stream!r} for {session_id!r}")

        prim_needed = ['Time']
        if lap_col_actual:
            prim_needed.append(lap_col_actual)
        if dist_col and dist_col not in prim_needed:
            prim_needed.append(dist_col)
        prim_arrays, _, meta = telemetry_store.read_driver_columns(
            tel_dir, stem, requested_channels=prim_needed, track_data=track_info
        )
        prim_time = prim_arrays.get('Time')
        if prim_time is None:
            raise ValueError(f"Time column missing in primary telemetry for session_id={session_id!r}")
        prim_lap = prim_arrays.get(lap_col_actual) if lap_col_actual else None
        prim_dist = prim_arrays.get(dist_col) if dist_col else None

        day_offset_s = 0.0
        prim_date_str = str(meta.get('session_start_date') or '')
        aux_date_str = str((aux_manifest.get('metadata') or {}).get('session_start_date') or '')
        if prim_date_str and aux_date_str:
            try:
                p_dt = datetime.date.fromisoformat(prim_date_str[:10])
                a_dt = datetime.date.fromisoformat(aux_date_str[:10])
                day_offset_s = float((a_dt - p_dt).days * 86400)
            except ValueError:
                day_offset_s = 0.0

        time_arr = aux_time_raw + day_offset_s if day_offset_s != 0.0 else aux_time_raw
        lap_arr, dist_arr = _interpolate_primary_lap_and_dist_to_aux(
            time_arr, prim_time, prim_lap, prim_dist
        )
        col_arrays = aux_arrays
        selected_pairs = aux_selected_pairs
        sample_rate_hz = 500.0
    else:
        reserved_lower = {'record', 'time'}
        if lap_col_actual:
            reserved_lower.add(lap_col_actual.lower())
            reserved_lower.add('lap')
        if dist_col:
            reserved_lower.update({dist_col.lower(), 'lap distance', 'lap distance (m)', 'lapdistance'})

        selected_pairs = []
        seen_out: set[str] = set()
        if channels is None:
            for col_h in avail_cols:
                if col_h.lower() not in reserved_lower and col_h not in seen_out:
                    seen_out.add(col_h)
                    selected_pairs.append((col_h, col_h))
        else:
            for ch in channels:
                if ch.lower() in reserved_lower:
                    continue
                matched = next((h for h in avail_cols if h == ch or h.lower() == ch.lower()), None)
                if matched is None:
                    raise ValueError(f"Channel {ch!r} not found in telemetry columns: {avail_cols}")
                if matched.lower() in reserved_lower:
                    continue
                out_label = matched
                if out_label not in seen_out:
                    seen_out.add(out_label)
                    selected_pairs.append((out_label, matched))

        needed_cols = ['Time']
        if lap_col_actual:
            needed_cols.append(lap_col_actual)
        if dist_col and dist_col not in needed_cols:
            needed_cols.append(dist_col)
        if load_data_columns:
            for _, src_col in selected_pairs:
                if src_col not in needed_cols:
                    needed_cols.append(src_col)

        col_arrays, _, meta = telemetry_store.read_driver_columns(
            tel_dir, stem, requested_channels=needed_cols, track_data=track_info
        )

        raw_time_arr = col_arrays.get('Time')
        if raw_time_arr is None:
            raise ValueError(f"Time column missing in telemetry for session_id={session_id!r}")
        time_arr = raw_time_arr
        lap_arr = col_arrays.get(lap_col_actual) if lap_col_actual else None
        dist_arr = col_arrays.get(dist_col) if dist_col else None
        sample_rate_hz = 100.0

    est_sr = telemetry_brtc.estimate_sample_rate_hz(time_arr)
    if est_sr is not None:
        sample_rate_hz = est_sr

    mask = np.isfinite(time_arr)
    if laps is not None:
        if lap_arr is None:
            raise ValueError(f"Lap column not available in telemetry for session_id={session_id!r}")
        target_raw = [norm_to_raw.get(int(lp), int(lp)) for lp in laps]
        lap_ints_full = np.round(np.nan_to_num(lap_arr, nan=-999999.0)).astype(np.int64)
        mask = mask & np.isin(lap_ints_full, target_raw)

    if start_m is not None or end_m is not None:
        if dist_arr is None:
            raise ValueError(f"Lap Distance column not available in telemetry for session_id={session_id!r}")
        mask = mask & np.isfinite(dist_arr)
        if start_m is not None:
            mask = mask & (dist_arr >= float(start_m))
        if end_m is not None:
            mask = mask & (dist_arr <= float(end_m))

    row_count = int(np.sum(mask))
    out_columns: list[str] = ['Time']
    norm_lap_int16: np.ndarray | None = None
    slice_laps: list[int] = []

    if lap_arr is not None:
        out_columns.append('Lap')
        lap_slice = np.asarray(lap_arr[mask], dtype=np.float64)
        finite_lap = np.isfinite(lap_slice)
        norm_lap_int16 = np.full(lap_slice.shape, -1, dtype=np.int16)
        if np.any(finite_lap):
            raw_ints = np.rint(lap_slice[finite_lap]).astype(np.int64)
            if raw_to_norm:
                uniq_raw, inv = np.unique(raw_ints, return_inverse=True)
                uniq_norm = np.array([raw_to_norm.get(int(r), int(r)) for r in uniq_raw], dtype=np.int16)
                norm_lap_int16[finite_lap] = uniq_norm[inv]
            else:
                norm_lap_int16[finite_lap] = raw_ints.astype(np.int16)
            slice_laps = sorted(int(x) for x in np.unique(norm_lap_int16[finite_lap]) if int(x) >= 0)

    if dist_col is not None and dist_arr is not None:
        out_columns.append('Lap Distance')

    for out_label, _ in selected_pairs:
        out_columns.append(out_label)

    arrays_out: dict[str, np.ndarray] = {}
    if load_data_columns:
        t_slice = np.asarray(time_arr[mask], dtype=np.float64)
        arrays_out['Time'] = np.where(np.isfinite(t_slice), t_slice, np.nan).astype(np.float64, copy=False)
        if norm_lap_int16 is not None:
            arrays_out['Lap'] = norm_lap_int16
        if dist_col is not None and dist_arr is not None:
            d_slice = np.asarray(dist_arr[mask], dtype=np.float64)
            arrays_out['Lap Distance'] = np.where(np.isfinite(d_slice), d_slice, np.nan).astype(np.float32)
        for out_label, src_col in selected_pairs:
            is_f64 = out_label.lower() in FLOAT64_CHANNELS or src_col.lower() in FLOAT64_CHANNELS
            target_dtype = np.float64 if is_f64 else np.float32
            arr_c = col_arrays.get(src_col)
            if arr_c is None:
                arrays_out[out_label] = np.full(row_count, np.nan, dtype=target_dtype)
                continue
            sliced = np.asarray(arr_c[mask], dtype=np.float64)
            if norm_aux_stream is None and src_col.lower() == 'speed':
                sliced = sliced * 3.6
            arrays_out[out_label] = np.where(np.isfinite(sliced), sliced, np.nan).astype(target_dtype, copy=False)

    drv_final = resolved_driver or str(meta.get('driver_name') or driver_name or '')
    cam_proj = (
        telemetry_brtc.normalize_camera_projection(meta.get('camera_projection'))
        or telemetry_brtc.normalize_camera_projection(getattr(s0, 'camera_projection', None))
        or telemetry_store.extract_camera_projection(tel_dir, stem)
    )

    meta_dict: dict[str, Any] = {
        'schema': NPZ_SCHEMA,
        'session_id': s0.session_id if s0 is not None else session_id,
        'date': s0.date if s0 is not None else date,
        'track': s0.track_name if s0 is not None else track,
        'driver_name': drv_final,
        'raw_aux_stream': norm_aux_stream,
        'sample_rate_hz': sample_rate_hz,
        'row_count': row_count,
        'laps': slice_laps,
        'columns': out_columns,
    }
    if cam_proj is not None:
        meta_dict['camera_projection'] = cam_proj

    return meta_dict, arrays_out


def get_telemetry_data_impl(
    session_id: str,
    track: str,
    date: str,
    channels: list[str] | None = None,
    driver_name: str | None = None,
    laps: list[int] | None = None,
    start_m: float | None = None,
    end_m: float | None = None,
    raw_aux_stream: str | None = None,
) -> dict[str, Any]:
    """Validate slice and return compact brbr.telemetry_npz.v1 metadata receipt with signed npz_url."""
    meta_dict, _ = _prepare_telemetry_slice(
        session_id=session_id,
        track=track,
        date=date,
        channels=channels,
        driver_name=driver_name,
        laps=laps,
        start_m=start_m,
        end_m=end_m,
        raw_aux_stream=raw_aux_stream,
        load_data_columns=False,
        enforce_request_acl=True,
    )

    out_columns: list[str] = meta_dict['columns']
    payload_core: dict[str, Any] = {
        'v': 1,
        'sid': meta_dict['session_id'],
        'trk': meta_dict['track'],
        'dt': meta_dict['date'],
        'drv': meta_dict['driver_name'] or driver_name,
        'ch': out_columns if channels is not None else None,
        'laps': [int(lp) for lp in laps] if laps is not None else None,
        's_m': float(start_m) if start_m is not None else None,
        'e_m': float(end_m) if end_m is not None else None,
        'aux': meta_dict['raw_aux_stream'],
    }
    token, _ = create_npz_token(payload_core, ttl_s=DEFAULT_NPZ_TTL_S)
    base_url = resolve_public_base_url()
    npz_url = f'{base_url}/api/telemetry/npz?token={token}'

    dtypes_map: dict[str, str] = {}
    for col in out_columns:
        if col == 'Lap':
            dtypes_map[col] = 'int16'
        elif col.lower() in FLOAT64_CHANNELS:
            dtypes_map[col] = 'float64'
    dtypes_map['default'] = 'float32'
    dtypes_map['__meta__'] = 'str'

    receipt: dict[str, Any] = {
        'schema': NPZ_SCHEMA,
        'format': 'npz',
        'npz_url': npz_url,
        'expires_in_s': DEFAULT_NPZ_TTL_S,
        'session_id': meta_dict['session_id'],
        'date': meta_dict['date'],
        'track': meta_dict['track'],
        'driver_name': meta_dict['driver_name'],
        'raw_aux_stream': meta_dict['raw_aux_stream'],
        'sample_rate_hz': meta_dict['sample_rate_hz'],
        'row_count': meta_dict['row_count'],
        'laps': meta_dict['laps'],
        'columns': out_columns,
        'dtypes': dtypes_map,
    }
    if 'camera_projection' in meta_dict:
        receipt['camera_projection'] = meta_dict['camera_projection']
    receipt['python_load_example'] = PYTHON_LOAD_EXAMPLE
    return receipt


def render_telemetry_npz_from_token(
    token: str,
    now: float | None = None,
) -> tuple[bytes, dict[str, Any], str]:
    """Verify signed token, recompute requested slice statelessly, and pack .npz bytes."""
    payload, etag = verify_npz_token(token, now=now)
    raw_ch = payload.get('ch')
    ch_list = [str(c) for c in raw_ch] if isinstance(raw_ch, list) else None
    raw_laps = payload.get('laps')
    laps_list = [int(lp) for lp in raw_laps] if isinstance(raw_laps, list) else None
    s_m = float(payload['s_m']) if payload.get('s_m') is not None else None
    e_m = float(payload['e_m']) if payload.get('e_m') is not None else None
    drv = str(payload['drv']) if payload.get('drv') else None
    aux = str(payload['aux']) if payload.get('aux') else None

    meta_dict, arrays_out = _prepare_telemetry_slice(
        session_id=str(payload['sid']),
        track=str(payload['trk']),
        date=str(payload['dt']),
        channels=ch_list,
        driver_name=drv,
        laps=laps_list,
        start_m=s_m,
        end_m=e_m,
        raw_aux_stream=aux,
        load_data_columns=True,
        enforce_request_acl=False,
    )
    npz_bytes = pack_telemetry_npz(meta_dict, arrays_out)
    return npz_bytes, meta_dict, etag
