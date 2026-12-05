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

"""Path-traversal and input-validation security tests for race_db.py."""

import os
from pathlib import Path

import pytest

from race_db import RaceDB, check_for_dir_traversal

TESTDATA_DIR = os.path.join(os.path.dirname(__file__), '..', 'testdata', 'race_db')


def test_check_for_dir_traversal() -> None:
    check_for_dir_traversal(['valid_league', ['league1', 'league2'], ('a', 'b'), None])

    for bad_input in (
        ['../hidden'], ['/etc/passwd'], [['valid', '../invalid']], ['val1', 'val2', '../val3'], ['bad\x00name'],
    ):
        with pytest.raises(ValueError, match='Security error'):
            check_for_dir_traversal(bad_input)


def test_race_db_path_safety_and_query_traversal(tmp_path: Path) -> None:
    # Base dir containing '..' is canonicalized via realpath
    db = RaceDB(base_dir=os.path.join(TESTDATA_DIR, '..', 'race_db'), db_config={})
    assert '..' not in db.base_dir
    assert db.base_dir == os.path.realpath(TESTDATA_DIR)

    safe_path = os.path.join(db.base_dir, 'foo', 'bar.csv')
    unsafe_path = os.path.join(os.path.dirname(db.base_dir), 'secrets.txt')
    assert db._check_path_is_safe(safe_path) is True
    assert db._check_path_is_safe(db.base_dir) is True
    assert db._check_path_is_safe(os.path.dirname(db.base_dir)) is False
    assert db._check_path_is_safe(unsafe_path) is False

    for bad_kw in ({'leagues': '../etc/passwd'}, {'date': '/absolute/path'}):
        with pytest.raises(ValueError, match='Security error'):
            db.load(**bad_kw)

    with pytest.raises(ValueError, match='Security error'):
        db.find_sessions(track='..\\windows\\style')

    db.check_media_file_permissions('safe_video.mp4', db.base_dir)
    with pytest.raises(ValueError, match='Security error'):
        db.check_media_file_permissions('../escape.mp4', db.base_dir)

    outside = tmp_path / 'secret.json'
    outside.write_text('{"secret": 1}', encoding='utf-8')
    sym_root = tmp_path / 'db_root'
    champ_dir = sym_root / 'fat_pro' / 'cadet'
    champ_dir.mkdir(parents=True)
    (champ_dir / 'championship_2026.json').symlink_to(outside)
    sym_media = sym_root / 'meeting' / 'escape.mp4'
    sym_media.parent.mkdir(parents=True)
    sym_media.symlink_to(outside)

    sym_db = RaceDB(base_dir=str(sym_root), db_config={})
    assert sym_db.get_championship('fat_pro/nested', 'cadet', '2026') is None
    assert sym_db.get_championship('fat_pro', 'cadet', '2026') is None
    with pytest.raises(ValueError, match='Security error'):
        sym_db.check_media_file_permissions('escape.mp4', str(sym_media.parent))
