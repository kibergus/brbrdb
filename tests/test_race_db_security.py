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

import pytest

from race_db import RaceDB, check_for_dir_traversal

TESTDATA_DIR = os.path.join(os.path.dirname(__file__), '..', 'testdata', 'race_db')


def test_check_for_dir_traversal() -> None:
    check_for_dir_traversal(['valid_league', ['league1', 'league2'], ('a', 'b'), None])

    for bad_input in (['../hidden'], ['/etc/passwd'], [['valid', '../invalid']], ['val1', 'val2', '../val3']):
        with pytest.raises(ValueError, match='Security error'):
            check_for_dir_traversal(bad_input)


def test_race_db_path_safety_and_query_traversal() -> None:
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
