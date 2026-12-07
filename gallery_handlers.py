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

"""Gallery routes and helpers.

All routes under /gallery, /photo_file, /video_file and /photo_crop live here.
The module exposes ``gallery_blueprint`` which is registered in app.py.
"""

from typing import Any
import datetime
import io
import json
import logging
import math
import os

from flask import (
    Blueprint, Response, abort, render_template, request, send_file, url_for
)
from PIL import Image as PILImage

import aliases
import auth
import race_db
from database import db, config
from race_tools import sanitize

logger = logging.getLogger(__name__)
gallery_blueprint = Blueprint('gallery', __name__)


# ---------------------------------------------------------------------------
# Helper: media-directory safety
# ---------------------------------------------------------------------------

def _require_media_dir() -> str:
    """Return the configured media_dir or abort with 500."""
    media_dir = config.get('media_dir')
    if not media_dir:
        abort(500, description="'media_dir' must be specified in config.json")
    return media_dir


def _validate_media_segments(league: str, meeting_folder: str, filename: str) -> None:
    """Reject traversal segments and path separators inside league or meeting_folder."""
    race_db.check_for_dir_traversal([league, meeting_folder, filename])
    if '/' in league or '\\' in league or '/' in meeting_folder or '\\' in meeting_folder:
        raise ValueError('Invalid path segment')


def _is_within_dir(base_dir: str, candidate_path: str) -> bool:
    """Return True when *candidate_path* resolves inside *base_dir*."""
    real_base = os.path.realpath(base_dir)
    real_candidate = os.path.realpath(candidate_path)
    try:
        return os.path.commonpath([real_base, real_candidate]) == real_base
    except ValueError:
        return False


def _is_valid_iso_date(value: str) -> bool:
    """Return True if *value* is a valid YYYY-MM-DD calendar date."""
    if len(value) != 10:
        return False
    try:
        datetime.datetime.strptime(value, '%Y-%m-%d')
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Photo / video file-serving routes
# ---------------------------------------------------------------------------

@gallery_blueprint.route('/video_file/<league>/<meeting_folder>/<path:filename>')
def serve_video(league: str, meeting_folder: str, filename: str) -> Response:
    try:
        _validate_media_segments(league, meeting_folder, filename)
    except ValueError:
        abort(400, description="Invalid path")

    if not auth.get_current_acl().get('see_videos'):
        abort(403, description='Access to video files is restricted')

    media_dir = _require_media_dir()
    video_dir = os.path.join(media_dir, league, meeting_folder, 'video')

    if os.path.exists(video_dir) and _is_within_dir(media_dir, video_dir):
        media_path = os.path.join(video_dir, filename)
        if not os.path.exists(media_path):
            base_name = os.path.basename(filename)
            for root, _, files in os.walk(video_dir):
                if base_name in files:
                    media_path = os.path.join(root, base_name)
                    break
        if os.path.exists(media_path) and _is_within_dir(video_dir, media_path):
            return send_file(media_path)

    abort(404)


def find_photo_file(media_dir: str, league: str, meeting_folder: str, filename: str) -> str | None:
    """Walk the photo directory tree and return the full path for *filename*."""
    try:
        _validate_media_segments(league, meeting_folder, filename)
    except ValueError:
        return None
    photo_dir = os.path.join(media_dir, league, meeting_folder, 'photo')
    if not os.path.exists(photo_dir) or not _is_within_dir(media_dir, photo_dir):
        return None
    direct = os.path.join(photo_dir, filename)
    if os.path.isfile(direct) and _is_within_dir(photo_dir, direct):
        return direct
    base_name = os.path.basename(filename)
    for root, _, files in os.walk(photo_dir):
        if base_name in files:
            candidate = os.path.join(root, base_name)
            if _is_within_dir(photo_dir, candidate):
                return candidate
    return None


@gallery_blueprint.route('/photo_file/<league>/<meeting_folder>/<path:filename>')
def serve_photo(league: str, meeting_folder: str, filename: str) -> Response:
    try:
        _validate_media_segments(league, meeting_folder, filename)
    except ValueError:
        abort(400, description="Invalid path")

    acl = auth.get_current_acl()
    if not acl.get('see_photos') and not acl.get('see_videos'):
        abort(403, description='Access to photos is restricted')

    media_dir = _require_media_dir()
    real_media_dir = os.path.realpath(media_dir)
    photo_dir = os.path.join(real_media_dir, league, meeting_folder, 'photo')
    photo_path = find_photo_file(real_media_dir, league, meeting_folder, filename)
    if photo_path and _is_within_dir(photo_dir, photo_path):
        return send_file(photo_path)

    abort(404)


@gallery_blueprint.route('/photo_crop')
def photo_crop() -> Response:
    acl = auth.get_current_acl()
    if not acl.get('see_photos') and not acl.get('see_videos'):
        abort(403, description='Access to photos is restricted')

    league = request.args.get('league')
    meeting_folder = request.args.get('meeting_folder')
    filename = request.args.get('filename')

    try:
        norm_x = float(request.args.get('x', 0))
        norm_y = float(request.args.get('y', 0))
        norm_w = float(request.args.get('w', 1))
        norm_h = float(request.args.get('h', 1))
    except (ValueError, TypeError):
        abort(400, description="Invalid crop coordinates")

    if not all(math.isfinite(v) for v in (norm_x, norm_y, norm_w, norm_h)):
        abort(400, description="Invalid crop coordinates")

    if not league or not meeting_folder or not filename:
        abort(400, description="Missing required parameters")

    try:
        _validate_media_segments(league, meeting_folder, filename)
    except ValueError:
        abort(400, description="Invalid path")

    media_dir = _require_media_dir()
    real_media_dir = os.path.realpath(media_dir)
    photo_dir = os.path.join(real_media_dir, league, meeting_folder, 'photo')
    photo_path = find_photo_file(real_media_dir, league, meeting_folder, filename)
    if not photo_path:
        abort(404)

    if not _is_within_dir(photo_dir, photo_path):
        abort(403)

    try:
        with PILImage.open(photo_path) as img:
            img_w, img_h = img.size

            crop_x = max(0, min(img_w - 1, int(norm_x * img_w)))
            crop_y = max(0, min(img_h - 1, int(norm_y * img_h)))
            crop_w = max(1, min(img_w - crop_x, int(norm_w * img_w)))
            crop_h = max(1, min(img_h - crop_y, int(norm_h * img_h)))

            cropped_img = img.crop((crop_x, crop_y, crop_x + crop_w, crop_y + crop_h))
            cropped_img = _apply_watermark(cropped_img)

            out_io = io.BytesIO()
            cropped_img.convert('RGB').save(out_io, 'JPEG', quality=95)
            out_io.seek(0)

            safe_name = os.path.basename(filename)
            dot_idx = safe_name.rfind('.')
            base_name = safe_name[:dot_idx] if dot_idx != -1 else safe_name
            ext = safe_name[dot_idx:] if dot_idx != -1 else '.jpg'
            download_name = f"{base_name}_cropped{ext}"

            return send_file(out_io, mimetype='image/jpeg', as_attachment=True,
                             download_name=download_name)
    except Exception:
        logger.exception('Image processing error for %s', photo_path)
        abort(500, description='Image processing error')


def _apply_watermark(img: Any) -> Any:
    """Overlay the BrBrKitten stamp on the bottom-right corner of *img*."""
    stamp_path = os.path.join(os.path.dirname(__file__), 'static', 'brbrkitten_bw.png')
    if not os.path.exists(stamp_path):
        return img

    with PILImage.open(stamp_path) as stamp:
        stamp_w = img.width // 6
        if stamp_w <= 0:
            return img

        stamp_aspect = stamp.width / stamp.height
        stamp_h = int(stamp_w / stamp_aspect)
        if stamp_h <= 0:
            return img

        # Dynamically retrieve Lanczos/Antialias filter to satisfy mypy
        resample_obj = getattr(PILImage, 'Resampling', PILImage)
        resample_filter = getattr(resample_obj, 'LANCZOS', 1)
        stamp_resized = stamp.resize((stamp_w, stamp_h), resample_filter)

        margin = int(img.width * 0.02)
        paste_x = img.width - stamp_w - margin
        paste_y = img.height - stamp_h - margin

        mask = stamp_resized if stamp_resized.mode in ('RGBA', 'LA') else None
        img.paste(stamp_resized, (paste_x, paste_y), mask)
        return img


# ---------------------------------------------------------------------------
# Gallery page routes
# ---------------------------------------------------------------------------

@gallery_blueprint.route('/gallery')
def gallery() -> tuple[str, int] | str:
    """Dispatch to the appropriate gallery sub-page based on query parameters."""
    if not auth.get_current_acl().get('see_gallery'):
        return render_template('gallery_restricted.html'), 403

    league = request.args.get('league')
    meeting_date = request.args.get('meeting')

    if not league:
        return _gallery_root()
    if not meeting_date:
        return _gallery_league(league)
    return _gallery_meeting(league, meeting_date)


# ---------------------------------------------------------------------------
# Gallery sub-pages
# ---------------------------------------------------------------------------

def _gallery_root() -> str:
    """Render the top-level gallery page listing all leagues that have media."""
    with db.conn.cursor() as cur:
        cur.execute('''
            SELECT
                m.league,
                COUNT(DISTINCT m.date) as meetings_count,
                COUNT(DISTINCT p.id) as photos_count,
                COUNT(DISTINCT v.id) as videos_count
            FROM meetings m
            LEFT JOIN photos p ON p.meeting_id = m.id
            LEFT JOIN videos v ON v.meeting_id = m.id
            GROUP BY m.league
            HAVING COUNT(DISTINCT p.id) > 0 OR COUNT(DISTINCT v.id) > 0
        ''')
        rows = cur.fetchall()

    leagues_with_media = sorted(
        [
            {
                'id': league_id,
                'name': aliases.get_league_name(league_id),
                'color': aliases.get_league_color(league_id),
                'meetings_count': meetings_count,
                'photos_count': photos_count,
                'videos_count': videos_count,
            }
            for league_id, meetings_count, photos_count, videos_count in rows
        ],
        key=lambda x: x['name'],
    )

    return render_template('gallery_root.html', leagues=leagues_with_media)


def _gallery_league(league: str) -> str:
    """Render the league gallery page listing all meetings that have media."""
    if league not in db.list_leagues():
        abort(404, description="League not found")

    with db.conn.cursor() as cur:
        cur.execute('''
            SELECT
                m.date,
                MAX(m.meeting_name) as meeting_name,
                MAX(m.track_name) as track_name,
                COUNT(DISTINCT p.id) as photos_count,
                COUNT(DISTINCT v.id) as videos_count
            FROM meetings m
            LEFT JOIN photos p ON p.meeting_id = m.id
            LEFT JOIN videos v ON v.meeting_id = m.id
            WHERE m.league = %s
            GROUP BY m.date
            HAVING COUNT(DISTINCT p.id) > 0 OR COUNT(DISTINCT v.id) > 0
            ORDER BY m.date DESC
        ''', (league,))
        rows = cur.fetchall()

    meetings_with_media = [
        {
            'name': name,
            'date': str(date),
            'track': track,
            'photos_count': photos_count,
            'videos_count': videos_count,
        }
        for date, name, track, photos_count, videos_count in rows
    ]

    return render_template(
        'gallery_league.html',
        league=league,
        league_name=aliases.get_league_name(league),
        meetings=meetings_with_media,
    )


def _gallery_meeting(league: str, meeting_date: str) -> str:
    """Render the per-meeting gallery page with photos and videos."""
    if not _is_valid_iso_date(meeting_date):
        abort(400, description='Invalid meeting date')
    sessions = db.find_sessions(leagues=league, date=meeting_date)

    available_classes = sorted(list(set(c for s in sessions for c in s.class_name)))
    selected_class = request.args.get('class') or request.args.get('class_name')
    selected_album = request.args.get('album')
    selected_tags = _parse_selected_tags(request.args.getlist('tag'))
    selected_photo = request.args.get('photo')
    selected_video = request.args.get('video')
    if selected_photo:
        selected_photo = os.path.basename(selected_photo)
    if selected_video:
        selected_video = os.path.basename(selected_video)

    photos_rows, videos_rows = _fetch_media_rows(league, meeting_date)
    video_markers_map = _build_video_markers_map(sessions, league, meeting_date)
    photo_subfolder_map = _build_photo_subfolder_map(sessions, league)
    folder_to_session = _build_folder_to_session(sessions)
    session_by_id = {s.session_id: s for s in sessions}

    # If a specific photo is requested, ensure album, class, and tag filters do not hide it
    if selected_photo:
        photo_target = os.path.basename(selected_photo).lower()
        found_photo_meta = False
        matched_photo_tags_lower: set[str] = set()
        for row in photos_rows:
            fn, _, _, _, db_album, db_session_id, db_tags = row
            if os.path.basename(fn).lower() == photo_target:
                matched_photo_tags_lower.update(t.lower() for t in _normalize_tags(db_tags))
                if not found_photo_meta:
                    found_photo_meta = True
                    matched_s = session_by_id.get(db_session_id) if db_session_id else None
                    alb = db_album or photo_subfolder_map.get(fn.lower())
                    if not alb:
                        alb = (_clean_session_name(matched_s.session_name)
                               if matched_s else 'saturday')
                    if selected_album and alb and selected_album.lower() != alb.lower():
                        selected_album = alb
                    if selected_class and matched_s and matched_s.class_name:
                        if selected_class not in matched_s.class_name:
                            selected_class = None
        if found_photo_meta and selected_tags:
            if not all(t.lower() in matched_photo_tags_lower for t in selected_tags):
                selected_tags = []

    # If a specific video is requested, ensure album, class, and tag filters do not hide it
    if selected_video:
        video_target = os.path.basename(selected_video).lower()
        for row in videos_rows:
            fn, _, _, _, _, db_session_id = row
            if os.path.basename(fn).lower() == video_target:
                v_sessions = ([session_by_id[db_session_id]]
                              if db_session_id and db_session_id in session_by_id else [])
                alb = _determine_video_album(fn, v_sessions)
                if selected_album and alb and selected_album.lower() != alb.lower():
                    selected_album = alb
                if selected_class and v_sessions and v_sessions[0].class_name:
                    if selected_class not in v_sessions[0].class_name:
                        selected_class = None
                if selected_tags:
                    selected_tags = []
                break

    photos, photo_albums, available_tags = _process_photos(
        photos_rows, session_by_id, photo_subfolder_map, folder_to_session,
        league, selected_class, selected_album, selected_tags=selected_tags,
    )
    videos, video_albums = _process_videos(
        videos_rows, session_by_id, folder_to_session, sessions,
        league, meeting_date, selected_class, selected_album,
        video_markers_map, selected_tags=selected_tags,
    )

    canonical_by_lower = {t.lower(): t for t in available_tags}
    canonical_selected_tags = [canonical_by_lower.get(t.lower(), t) for t in selected_tags]
    filter_tags = _normalize_tags(available_tags + canonical_selected_tags)
    selected_tags_lower = {t.lower() for t in canonical_selected_tags}

    available_albums = _sort_albums_chronologically(
        photo_albums | video_albums,
        sessions,
    )

    first_session = sessions[0] if sessions else None
    track_name = first_session.track_name if first_session else 'unknown'

    meeting_class = selected_class or (available_classes[0] if available_classes else aliases.get_default_class(league))
    if aliases.is_sim_league(league):
        meeting_url = url_for(
            'location.telemetry_view',
            league=league,
            class_name=meeting_class,
            date=meeting_date,
            track=track_name,
        )
    else:
        meeting_url = url_for(
            'meeting_view',
            league=league,
            class_name=meeting_class,
            date=meeting_date,
            track=track_name,
        )

    session_url = None
    session_name = None
    if selected_album:
        matched_session = folder_to_session.get(selected_album.lower())

        if not matched_session:
            for s in sessions:
                clean_name = _clean_session_name(s.session_name)
                stripped_name = sanitize.strip_race_prefix(s.session_name)
                if (
                    s.session_name.lower() == selected_album.lower()
                    or clean_name.lower() == selected_album.lower()
                    or stripped_name.lower() == selected_album.lower()
                ):
                    matched_session = s
                    break

        if not matched_session:
            for p in photos:
                if p.get('sessions'):
                    sess_info = p['sessions'][0]
                    matched_session = session_by_id.get(sess_info['session_id'])
                    if matched_session:
                        break
            if not matched_session:
                for v in videos:
                    if v.get('sessions'):
                        sess_info = v['sessions'][0]
                        matched_session = session_by_id.get(sess_info['session_id'])
                        if matched_session:
                            break

        if matched_session:
            sess_class = selected_class or (
                matched_session.class_name[0] if matched_session.class_name else meeting_class
            )
            session_url = url_for(
                'session_view',
                league=league,
                class_name=sess_class,
                date=meeting_date,
                track=track_name,
                session_id=matched_session.session_id,
            )
            session_name = sanitize.strip_race_prefix(matched_session.session_name)

    return render_template(
        'gallery.html',
        league=league,
        meeting_date=meeting_date,
        track=track_name,
        available_classes=available_classes,
        available_albums=available_albums,
        available_tags=available_tags,
        filter_tags=filter_tags,
        selected_class=selected_class,
        selected_album=selected_album,
        selected_tags=canonical_selected_tags,
        selected_tags_lower=selected_tags_lower,
        selected_photo=selected_photo,
        selected_video=selected_video,
        photos=photos,
        videos=videos,
        meeting_url=meeting_url,
        session_url=session_url,
        session_name=session_name,
    )


# ---------------------------------------------------------------------------
# Filtering helpers
# ---------------------------------------------------------------------------


def _clean_session_name(session_name: str) -> str:
    """Normalise a session name for album-matching purposes."""
    return ' '.join(sanitize.strip_race_prefix(session_name).replace('/', ' ').split())


def _normalize_tags(raw_tags: Any) -> list[str]:
    """Normalize, deduplicate case-insensitively, and sort photo tag strings."""
    if not raw_tags:
        return []
    seen: dict[str, str] = {}
    for raw in raw_tags:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen[key] = cleaned
    return sorted(seen.values(), key=lambda t: (t.lower(), t))


def _parse_selected_tags(raw_tags: list[str]) -> list[str]:
    """Normalize selected tag query params, deduplicating case-insensitively in order."""
    seen: dict[str, str] = {}
    for raw in raw_tags:
        cleaned = raw.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen[key] = cleaned
    return list(seen.values())


# ---------------------------------------------------------------------------
# Database fetch helpers
# ---------------------------------------------------------------------------

def _fetch_media_rows(league: str, meeting_date: str) -> tuple[list, list]:
    """Return (photos_rows, videos_rows) for the given meeting."""
    with db.conn.cursor() as cur:
        cur.execute('''
            SELECT
                p.filename,
                p.taken_at,
                p.meeting_id,
                m.meeting_dir,
                p.album,
                p.session_id,
                COALESCE(
                    ARRAY_AGG(pt.tag ORDER BY LOWER(pt.tag), pt.tag) FILTER (WHERE pt.tag IS NOT NULL),
                    ARRAY[]::TEXT[]
                ) AS tags
            FROM photos p
            JOIN meetings m ON p.meeting_id = m.id
            LEFT JOIN photo_tags pt ON pt.photo_id = p.id
            WHERE m.league = %s AND m.date = %s
            GROUP BY p.id, p.filename, p.taken_at, p.meeting_id, m.meeting_dir, p.album, p.session_id
            ORDER BY p.taken_at ASC
        ''', (league, meeting_date))
        photos_rows = cur.fetchall()

        cur.execute('''
            SELECT v.filename, v.start_time, v.end_time, v.meeting_id, m.meeting_dir, v.session_id
            FROM videos v
            JOIN meetings m ON v.meeting_id = m.id
            WHERE m.league = %s AND m.date = %s
            ORDER BY v.start_time ASC
        ''', (league, meeting_date))
        videos_rows = cur.fetchall()

    return photos_rows, videos_rows


# ---------------------------------------------------------------------------
# Lookup-map builders
# ---------------------------------------------------------------------------

def _build_video_markers_map(
    sessions: list, league: str, meeting_date: str
) -> dict[str, list[dict[str, Any]]]:
    """Build a {basename -> [marker, ...]} map for lap markers on videos."""
    video_markers_map: dict[str, list[dict[str, Any]]] = {}
    for s in sessions:
        s_class = s.class_name[0] if s.class_name else 'cadet'
        df = db.load(leagues=league, classes=s_class, date=meeting_date, track=s.track_name)
        if df.empty:
            continue
        session_data = df[df['SessionID'] == s.session_id]
        if session_data.empty:
            continue

        for ov in db.get_overlapping_videos(s, session_data):
            vfilename = ov['filename']
            if vfilename not in video_markers_map:
                video_markers_map[vfilename] = []
            for marker in ov['markers']:
                video_markers_map[vfilename].append({
                    'driver': marker['driver'],
                    'lap': int(marker['lap']),
                    'video_time': marker['video_time'],
                    'lap_time': float(marker['lap_time']),
                    'session_id': s.session_id,
                    'session_name': sanitize.strip_race_prefix(s.session_name),
                })
    return video_markers_map


def _build_photo_subfolder_map(sessions: list, league: str) -> dict[str, str]:
    """Return {filename_lower -> subfolder_name} from the on-disk photo directory."""
    media_dir = config.get('media_dir')
    if not media_dir or not sessions:
        return {}

    meeting_folder = sessions[0].meeting_folder
    photo_dir = os.path.join(media_dir, league, meeting_folder, 'photo')
    if not os.path.exists(photo_dir):
        return {}

    photo_subfolder_map: dict[str, str] = {}
    for entry in os.scandir(photo_dir):
        if entry.is_dir():
            for file_entry in os.scandir(entry.path):
                if file_entry.is_file() and not file_entry.name.startswith('.'):
                    photo_subfolder_map[file_entry.name.lower()] = entry.name
    return photo_subfolder_map


def _build_folder_to_session(sessions: list) -> dict[str, Any]:
    """Return {clean_session_name_lower -> session} for album-to-session lookup."""
    return {_clean_session_name(s.session_name).lower(): s for s in sessions}


# ---------------------------------------------------------------------------
# Media-item builders
# ---------------------------------------------------------------------------


def _process_photos(
    photos_rows: list,
    session_by_id: dict,
    photo_subfolder_map: dict[str, str],
    folder_to_session: dict,
    league: str,
    selected_class: str | None,
    selected_album: str | None,
    selected_tags: list[str] | None = None,
) -> tuple[list[dict[str, Any]], set[str], list[str]]:
    """Build the list of photo dicts for the template, applying filters and deduplication.

    Returns (photos, available_albums_set, available_tags_list) where available_albums_set is
    collected before the album filter and available_tags_list is collected after class and
    album filters (and deduplication) but before the tag filter.
    """
    seen: dict[str, dict[str, Any]] = {}
    available_albums: set[str] = set()

    for row in photos_rows:
        filename, taken_at, meeting_id, meeting_dir, db_album, db_session_id, db_tags = row
        meeting_folder = os.path.basename(meeting_dir)

        matched_sess = session_by_id.get(db_session_id) if db_session_id else None

        album = db_album
        if not album:
            album = photo_subfolder_map.get(filename.lower())
        if not album:
            album = (_clean_session_name(matched_sess.session_name)
                     if matched_sess else 'saturday')

        if not matched_sess:
            matched_sess = folder_to_session.get(album.lower())

        # Filter by class
        if selected_class and matched_sess:
            if selected_class not in matched_sess.class_name:
                continue

        available_albums.add(album)

        # Filter by album
        if selected_album and album.lower() != selected_album.lower():
            continue

        base_fn = os.path.basename(filename).lower()
        has_prefix = '/' in filename or '\\' in filename
        tags = _normalize_tags(db_tags)

        base_name, _ = os.path.splitext(filename)
        photo_item = {
            'filename': filename,
            'taken_at': taken_at.isoformat() if taken_at else None,
            'meeting_id': meeting_id,
            'meeting_folder': meeting_folder,
            'thumb_url': url_for('gallery.serve_photo', league=league,
                                 meeting_folder=meeting_folder,
                                 filename=base_name + '.thumb.jpg'),
            'small_url': url_for('gallery.serve_photo', league=league,
                                 meeting_folder=meeting_folder,
                                 filename=base_name + '.small.jpg'),
            'full_url': url_for('gallery.serve_photo', league=league,
                                meeting_folder=meeting_folder, filename=filename),
            'album': album,
            'sessions': _session_links([matched_sess] if matched_sess else []),
            'tags': tags,
        }

        # Prefer the entry that has a folder prefix (more specific path), merging tags
        if base_fn in seen:
            merged_tags = _normalize_tags(seen[base_fn]['tags'] + tags)
            existing_has_prefix = '/' in seen[base_fn]['filename'] or '\\' in seen[base_fn]['filename']
            if has_prefix and not existing_has_prefix:
                photo_item['tags'] = merged_tags
                seen[base_fn] = photo_item
            else:
                seen[base_fn]['tags'] = merged_tags
        else:
            seen[base_fn] = photo_item

    available_tags = _normalize_tags([t for item in seen.values() for t in item['tags']])

    photos = list(seen.values())
    if selected_tags:
        selected_tags_lower = {t.lower() for t in selected_tags}
        photos = [
            p for p in photos
            if selected_tags_lower.issubset({t.lower() for t in p['tags']})
        ]
    photos.sort(key=lambda x: x['taken_at'] or '')
    return photos, available_albums, available_tags


def _load_meeting_spherical_videos(
    media_dir: str | None, league: str, meeting_folder: str, meeting_dir: str | None
) -> set[str]:
    """Return a set of lowercase basenames for videos marked as spherical."""
    spherical_set: set[str] = set()
    if meeting_dir and os.path.exists(meeting_dir):
        v_json_path = os.path.join(meeting_dir, 'video.json')
        if os.path.exists(v_json_path):
            try:
                with open(v_json_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    for k, v in data.items():
                        if isinstance(v, dict) and v.get('spherical'):
                            spherical_set.add(os.path.basename(k).lower())
            except Exception as e:
                logger.debug('Error reading %s: %s', v_json_path, e)

    if media_dir:
        video_dir = os.path.join(media_dir, league, meeting_folder, 'video')
        if os.path.exists(video_dir):
            for root, _, files in os.walk(video_dir):
                if 'video.json' in files:
                    try:
                        with open(os.path.join(root, 'video.json'), 'r', encoding='utf-8') as f:
                            data = json.load(f)
                            for k, v in data.items():
                                if isinstance(v, dict) and v.get('spherical'):
                                    spherical_set.add(os.path.basename(k).lower())
                    except Exception as e:
                        logger.debug('Error reading video.json in %s: %s', root, e)
    return spherical_set


def _process_videos(
    videos_rows: list,
    session_by_id: dict,
    folder_to_session: dict,
    sessions: list,
    league: str,
    meeting_date: str,
    selected_class: str | None,
    selected_album: str | None,
    video_markers_map: dict[str, list[dict[str, Any]]],
    selected_tags: list[str] | None = None,
) -> tuple[list[dict[str, Any]], set[str]]:
    """Build the list of video dicts for the template, applying filters and deduplication.

    Returns (videos, available_albums_set).
    """
    seen: dict[str, dict[str, Any]] = {}
    available_albums: set[str] = set()

    media_dir = config.get('media_dir')
    spherical_basenames: set[str] = set()
    if videos_rows:
        first_meeting_dir = videos_rows[0][4]
        first_meeting_folder = os.path.basename(first_meeting_dir)
        spherical_basenames = _load_meeting_spherical_videos(
            media_dir, league, first_meeting_folder, first_meeting_dir
        )

    for filename, start_time, end_time, meeting_id, meeting_dir, db_session_id in videos_rows:
        meeting_folder = os.path.basename(meeting_dir)

        video_sessions = ([session_by_id[db_session_id]]
                          if db_session_id and db_session_id in session_by_id else [])

        album = _determine_video_album(filename, video_sessions)
        matched_sess = video_sessions[0] if video_sessions else folder_to_session.get(album.lower())

        # Filter by class (session-less albums are kept)
        if selected_class and matched_sess:
            if selected_class not in matched_sess.class_name:
                continue

        available_albums.add(album)

        if selected_tags:
            continue

        # Filter by album
        if selected_album and album.lower() != selected_album.lower():
            continue

        base_fn = os.path.basename(filename).lower()
        has_prefix = '/' in filename or '\\' in filename

        dir_name = os.path.dirname(filename)
        base_name, _ = os.path.splitext(os.path.basename(filename))
        thumb_filename = (os.path.join(dir_name, base_name + '.small.jpg')
                          if dir_name else base_name + '.small.jpg')

        v_markers = sorted(
            video_markers_map.get(os.path.basename(filename), []),
            key=lambda m: m['video_time'],
        )

        is_spherical = base_fn in spherical_basenames

        video_item = {
            'filename': filename,
            'start_time': start_time.isoformat() if start_time else None,
            'end_time': end_time.isoformat() if end_time else None,
            'meeting_id': meeting_id,
            'meeting_folder': meeting_folder,
            'thumb_url': url_for('gallery.serve_video', league=league,
                                 meeting_folder=meeting_folder, filename=thumb_filename),
            'url': url_for('gallery.serve_video', league=league,
                           meeting_folder=meeting_folder, filename=filename),
            'markers': v_markers,
            'sessions': _session_links(video_sessions),
            'spherical': is_spherical,
        }

        if base_fn in seen:
            existing_has_prefix = '/' in seen[base_fn]['filename'] or '\\' in seen[base_fn]['filename']
            if has_prefix and not existing_has_prefix:
                seen[base_fn] = video_item
        else:
            seen[base_fn] = video_item

    videos = list(seen.values())
    videos.sort(key=lambda x: x['start_time'] or '')
    return videos, available_albums


def _determine_video_album(filename: str, video_sessions: list) -> str:
    """Resolve the album name for a video based on its path or associated session."""
    if '/' in filename or '\\' in filename:
        return filename.replace('\\', '/').split('/')[0]
    if video_sessions:
        return _clean_session_name(video_sessions[0].session_name)
    return 'saturday'


def _session_links(sessions: list) -> list[dict[str, Any]]:
    """Serialize a list of session objects to lightweight dicts for the template."""
    return [
        {
            'session_id': s.session_id,
            'session_name': sanitize.strip_race_prefix(s.session_name),
            'class_name': s.class_name[0] if s.class_name else 'cadet',
        }
        for s in sessions
    ]


def _sort_albums_chronologically(albums: set[str], sessions: list) -> list[str]:
    """Sort a set of album names chronologically based on their order in the sessions list."""
    session_order: dict[str, int] = {}
    for s in sessions:
        if s.session_name:
            clean_name = _clean_session_name(s.session_name).lower()
            if clean_name not in session_order:
                session_order[clean_name] = len(session_order)

    def sort_key(alb: str) -> tuple[int, str]:
        alb_lower = alb.lower()
        return session_order.get(alb_lower, 999999), alb.lower()

    return sorted(albums, key=sort_key)


def has_meeting_gallery(league: str, meeting_date: str) -> bool:
    """Return True if photos or videos exist in DB for the given league and meeting date."""
    if not meeting_date or not _is_valid_iso_date(meeting_date):
        return False
    acl = auth.get_current_acl()
    if not acl.get('see_gallery'):
        return False
    if not db or not db.conn:
        return False
    with db.conn.cursor() as cur:
        cur.execute('''
            SELECT 1
            FROM meetings m
            LEFT JOIN photos p ON p.meeting_id = m.id
            LEFT JOIN videos v ON v.meeting_id = m.id
            WHERE m.league = %s AND m.date = %s
            GROUP BY m.id
            HAVING COUNT(DISTINCT p.id) > 0 OR COUNT(DISTINCT v.id) > 0
            LIMIT 1
        ''', (league, meeting_date))
        return cur.fetchone() is not None


def has_league_gallery(league: str) -> bool:
    """Return True if photos or videos exist in DB for the given league."""
    acl = auth.get_current_acl()
    if not acl.get('see_gallery'):
        return False
    if not db or not db.conn:
        return False
    with db.conn.cursor() as cur:
        cur.execute('''
            SELECT 1
            FROM meetings m
            LEFT JOIN photos p ON p.meeting_id = m.id
            LEFT JOIN videos v ON v.meeting_id = m.id
            WHERE m.league = %s
            GROUP BY m.id
            HAVING COUNT(DISTINCT p.id) > 0 OR COUNT(DISTINCT v.id) > 0
            LIMIT 1
        ''', (league,))
        return cur.fetchone() is not None
