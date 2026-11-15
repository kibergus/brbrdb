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

"""Idempotent migration of on-disk .primary.brtc quaternions to unified Game NED + FRD."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from database import config  # noqa: E402
import telemetry_brtc  # noqa: E402
import telemetry_calculators  # noqa: E402
import telemetry_store  # noqa: E402

OLD_ORI_COLS = ('Ori Quat X', 'Ori Quat Y', 'Ori Quat Z', 'Ori Quat W')
NEW_ORI_COLS = ('Local Ori Quat X', 'Local Ori Quat Y', 'Local Ori Quat Z', 'Local Ori Quat W')
OLD_CAM_POS_COLS = ('Cam Pos X', 'Cam Pos Y', 'Cam Pos Z')
NEW_CAM_POS_COLS = ('Local Cam Pos X', 'Local Cam Pos Y', 'Local Cam Pos Z')
OLD_CAM_QUAT_COLS = ('Cam Quat X', 'Cam Quat Y', 'Cam Quat Z', 'Cam Quat W')
NEW_CAM_QUAT_COLS = ('Local Cam Quat X', 'Local Cam Quat Y', 'Local Cam Quat Z', 'Local Cam Quat W')

SIM_RFACTOR_LEAGUES = frozenset({'kartsim', 'rfactor2'})
SIM_AC_LEAGUES = frozenset({'ac', 'acevo', 'acr'})


def _quat_to_mat3(
    qx: np.ndarray, qy: np.ndarray, qz: np.ndarray, qw: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Convert quaternion arrays to (N, 3, 3) Hamilton matrices plus finite validity mask."""
    n = len(qx)
    mats = np.zeros((n, 3, 3), dtype=np.float64)
    valid = np.isfinite(qx) & np.isfinite(qy) & np.isfinite(qz) & np.isfinite(qw)
    norms = np.sqrt(np.where(valid, qx * qx + qy * qy + qz * qz + qw * qw, 1.0))
    valid &= norms > 1e-6
    if not np.any(valid):
        return mats, valid

    ix = qx[valid] / norms[valid]
    iy = qy[valid] / norms[valid]
    iz = qz[valid] / norms[valid]
    iw = qw[valid] / norms[valid]

    x2, y2, z2 = ix + ix, iy + iy, iz + iz
    xx, yy, zz = ix * x2, iy * y2, iz * z2
    xz, xy, yz = ix * z2, ix * y2, iy * z2
    wx, wy, wz = iw * x2, iw * y2, iw * z2

    mats[valid, 0, 0] = 1.0 - (yy + zz)
    mats[valid, 0, 1] = xy - wz
    mats[valid, 0, 2] = xz + wy
    mats[valid, 1, 0] = xy + wz
    mats[valid, 1, 1] = 1.0 - (xx + zz)
    mats[valid, 1, 2] = yz - wx
    mats[valid, 2, 0] = xz - wy
    mats[valid, 2, 1] = yz + wx
    mats[valid, 2, 2] = 1.0 - (xx + yy)
    return mats, valid


def _mat3_to_quat(
    mats: np.ndarray, valid: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Convert (N, 3, 3) proper rotation matrices to normalized NED + FRD quaternions."""
    n = mats.shape[0]
    nan_arr = np.full(n, np.nan, dtype=np.float64)
    qx = nan_arr.copy()
    qy = nan_arr.copy()
    qz = nan_arr.copy()
    qw = nan_arr.copy()
    if not np.any(valid):
        return qx, qy, qz, qw

    r = mats[valid]
    r00, r01, r02 = r[:, 0, 0], r[:, 0, 1], r[:, 0, 2]
    r10, r11, r12 = r[:, 1, 0], r[:, 1, 1], r[:, 1, 2]
    r20, r21, r22 = r[:, 2, 0], r[:, 2, 1], r[:, 2, 2]

    m_cnt = len(r)
    ox = np.zeros(m_cnt, dtype=np.float64)
    oy = np.zeros(m_cnt, dtype=np.float64)
    oz = np.zeros(m_cnt, dtype=np.float64)
    ow = np.ones(m_cnt, dtype=np.float64)

    trace = r00 + r11 + r22
    b0 = trace > 0.0
    b1 = (~b0) & (r00 > r11) & (r00 > r22)
    b2 = (~b0) & (~b1) & (r11 > r22)
    b3 = (~b0) & (~b1) & (~b2)

    if np.any(b0):
        s = 0.5 / np.sqrt(trace[b0] + 1.0)
        ow[b0] = 0.25 / s
        ox[b0] = (r21[b0] - r12[b0]) * s
        oy[b0] = (r02[b0] - r20[b0]) * s
        oz[b0] = (r10[b0] - r01[b0]) * s
    if np.any(b1):
        s = 2.0 * np.sqrt(np.maximum(1.0 + r00[b1] - r11[b1] - r22[b1], 1e-12))
        ow[b1] = (r21[b1] - r12[b1]) / s
        ox[b1] = 0.25 * s
        oy[b1] = (r01[b1] + r10[b1]) / s
        oz[b1] = (r02[b1] + r20[b1]) / s
    if np.any(b2):
        s = 2.0 * np.sqrt(np.maximum(1.0 + r11[b2] - r00[b2] - r22[b2], 1e-12))
        ow[b2] = (r02[b2] - r20[b2]) / s
        ox[b2] = (r01[b2] + r10[b2]) / s
        oy[b2] = 0.25 * s
        oz[b2] = (r12[b2] + r21[b2]) / s
    if np.any(b3):
        s = 2.0 * np.sqrt(np.maximum(1.0 + r22[b3] - r00[b3] - r11[b3], 1e-12))
        ow[b3] = (r10[b3] - r01[b3]) / s
        ox[b3] = (r02[b3] + r20[b3]) / s
        oy[b3] = (r12[b3] + r21[b3]) / s
        oz[b3] = 0.25 * s

    qx[valid] = ox
    qy[valid] = oy
    qz[valid] = oz
    qw[valid] = ow
    return telemetry_calculators.rotate_ned_quats_by_yaw_deg(qx, qy, qz, qw, 0.0)


def _rfactor_ori_quat_to_ned(
    qx: np.ndarray, qy: np.ndarray, qz: np.ndarray, qw: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Convert legacy isiMotor mOri quaternion (columns: Left, Up, Back) to Game NED + FRD."""
    m, valid = _quat_to_mat3(qx, qy, qz, qw)
    r = np.zeros_like(m)
    r[valid, 0, 0] = -m[valid, 2, 2]
    r[valid, 0, 1] = -m[valid, 2, 0]
    r[valid, 0, 2] = -m[valid, 2, 1]
    r[valid, 1, 0] = -m[valid, 0, 2]
    r[valid, 1, 1] = -m[valid, 0, 0]
    r[valid, 1, 2] = -m[valid, 0, 1]
    r[valid, 2, 0] = m[valid, 1, 2]
    r[valid, 2, 1] = m[valid, 1, 0]
    r[valid, 2, 2] = m[valid, 1, 1]
    return _mat3_to_quat(r, valid)


def _rfactor_cam_quat_to_ned(
    qx: np.ndarray, qy: np.ndarray, qz: np.ndarray, qw: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Convert legacy DirectX mCamOri quaternion (rows: Right, Up, Forward) to Game NED + FRD."""
    c, valid = _quat_to_mat3(qx, qy, qz, qw)
    r = np.zeros_like(c)
    r[valid, 0, 0] = c[valid, 2, 2]
    r[valid, 0, 1] = c[valid, 0, 2]
    r[valid, 0, 2] = -c[valid, 1, 2]
    r[valid, 1, 0] = c[valid, 2, 0]
    r[valid, 1, 1] = c[valid, 0, 0]
    r[valid, 1, 2] = -c[valid, 1, 0]
    r[valid, 2, 0] = -c[valid, 2, 1]
    r[valid, 2, 1] = -c[valid, 0, 1]
    r[valid, 2, 2] = c[valid, 1, 1]
    return _mat3_to_quat(r, valid)


def _is_dummy_identity_quat(cols: dict[str, np.ndarray]) -> bool:
    qx, qy, qz, qw = (cols[c] for c in OLD_ORI_COLS)
    valid = np.isfinite(qx) & np.isfinite(qy) & np.isfinite(qz) & np.isfinite(qw)
    if not np.any(valid):
        return True
    return bool(
        np.all(np.abs(qx[valid]) < 1e-5)
        and np.all(np.abs(qy[valid]) < 1e-5)
        and np.all(np.abs(qz[valid]) < 1e-5)
        and np.all(np.abs(np.abs(qw[valid]) - 1.0) < 1e-5)
    )


def _replace_column_order(
    col_order: list[str],
    renames: dict[str, str],
    drops: set[str],
) -> list[str]:
    out: list[str] = []
    for col in col_order:
        if col in drops:
            continue
        mapped = renames.get(col, col)
        if mapped not in out:
            out.append(mapped)
    return out


def migrate_primary_brtc(prim_path: Path, dry_run: bool = False) -> str:
    """Inspect and migrate a single .primary.brtc file; return status category string."""
    man = telemetry_brtc.read_brtc_manifest(str(prim_path))
    col_names = set((man.get('columns') or {}).keys())
    if 'Local Ori Quat X' in col_names:
        return 'already_migrated'

    has_old_ori = all(c in col_names for c in OLD_ORI_COLS)
    has_old_cam_pos = all(c in col_names for c in OLD_CAM_POS_COLS)
    has_old_cam_quat = all(c in col_names for c in OLD_CAM_QUAT_COLS)
    if not has_old_ori and not has_old_cam_pos and not has_old_cam_quat:
        return 'no_quaternions'

    meta = dict(man.get('metadata') or {})
    league = str(meta.get('league') or '').lower()
    cols = telemetry_brtc.read_brtc_columns(str(prim_path), manifest=man)

    renames: dict[str, str] = {}
    drops: set[str] = set()
    category = ''

    if league in SIM_RFACTOR_LEAGUES:
        category = 'kartsim_cam' if has_old_cam_quat else 'kartsim'
        if has_old_ori:
            nq = _rfactor_ori_quat_to_ned(*(cols[c] for c in OLD_ORI_COLS))
            for old_c, new_c, arr in zip(OLD_ORI_COLS, NEW_ORI_COLS, nq):
                del cols[old_c]
                cols[new_c] = arr
                renames[old_c] = new_c
        if has_old_cam_pos:
            for old_c, new_c in zip(OLD_CAM_POS_COLS, NEW_CAM_POS_COLS):
                cols[new_c] = cols.pop(old_c)
                renames[old_c] = new_c
        if has_old_cam_quat:
            ncq = _rfactor_cam_quat_to_ned(*(cols[c] for c in OLD_CAM_QUAT_COLS))
            for old_c, new_c, arr in zip(OLD_CAM_QUAT_COLS, NEW_CAM_QUAT_COLS, ncq):
                del cols[old_c]
                cols[new_c] = arr
                renames[old_c] = new_c
    elif league in SIM_AC_LEAGUES:
        category = league
        if has_old_ori:
            nq = telemetry_calculators.rotate_ned_quats_by_yaw_deg(
                cols['Ori Quat X'], cols['Ori Quat Y'], cols['Ori Quat Z'], cols['Ori Quat W'],
                180.0,
            )
            for old_c, new_c, arr in zip(OLD_ORI_COLS, NEW_ORI_COLS, nq):
                del cols[old_c]
                cols[new_c] = arr
                renames[old_c] = new_c
    elif has_old_ori and _is_dummy_identity_quat(cols):
        category = f'{league or "unknown"}_drop_dummy'
        for old_c in OLD_ORI_COLS:
            del cols[old_c]
            drops.add(old_c)
    else:
        raise ValueError(f'Unhandled league/quaternion layout in {prim_path}: league={league!r}')

    if dry_run:
        return category

    orig_order = [str(c) for c in man.get('column_order', list(cols.keys()))]
    new_order = _replace_column_order(orig_order, renames, drops)

    col_entries: dict[str, Any] = man.get('columns') or {}
    preferred_scales: dict[str, float] = {}
    for c_name in cols:
        if c_name in NEW_ORI_COLS or c_name in NEW_CAM_QUAT_COLS:
            preferred_scales[c_name] = 0.0001
        elif c_name in NEW_CAM_POS_COLS:
            preferred_scales[c_name] = 0.001
        else:
            info = col_entries.get(c_name)
            if isinstance(info, dict) and info.get('preferred_scale'):
                preferred_scales[c_name] = float(info['preferred_scale'])
            else:
                preferred_scales[c_name] = telemetry_store.default_brt1_scale_for_channel(c_name)

    telemetry_brtc.write_brtc(
        str(prim_path),
        columns=cols,
        metadata=meta,
        column_order=new_order,
        preferred_scales=preferred_scales,
        laps=man.get('laps'),
        calculators=man.get('calculators'),
    )

    deriv_path = Path(str(prim_path).replace('.primary.brtc', '.derived.brtc'))
    if deriv_path.exists():
        deriv_path.unlink()

    return category


def main() -> int:
    """CLI entry point to migrate all quaternion .primary.brtc sessions under data-dir."""
    parser = argparse.ArgumentParser(description='Migrate .primary.brtc quaternions to unified NED + FRD.')
    parser.add_argument(
        '--data-dir',
        default=config.get('data_dir', '/mnt/data/kibergus/karting/data'),
        help='Root telemetry data directory containing .primary.brtc files.',
    )
    parser.add_argument(
        '--dry-run',
        action='store_true',
        help='Inspect and report session counts without modifying files on disk.',
    )
    args = parser.parse_args()

    data_root = Path(args.data_dir)
    prim_files = sorted(data_root.rglob('*.primary.brtc'))
    counts: dict[str, int] = {}
    for prim_path in prim_files:
        status = migrate_primary_brtc(prim_path, dry_run=args.dry_run)
        counts[status] = counts.get(status, 0) + 1

    mode_label = 'DRY-RUN' if args.dry_run else 'APPLIED'
    print(f'[{mode_label}] Scanned {len(prim_files)} .primary.brtc files under {data_root}:')
    for key in sorted(counts):
        print(f'  {key}: {counts[key]}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
