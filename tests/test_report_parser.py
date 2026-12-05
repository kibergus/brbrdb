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

"""Tests for report_parser metadata extraction, path safety, and validation."""

from pathlib import Path
from typing import Any

import pytest

import report_parser


def test_parse_report_content_full_metadata_and_state() -> None:
    raw = """<!-- {
  "title": "Turn 4 Hairpin Analysis",
  "league": "kartsim",
  "class_name": "cadet",
  "date": "2026-08-21",
  "track": "Clay Pigeon",
  "session_id": "18_09_practice",
  "state": {
    "tab": "map",
    "sort": "turn",
    "turn": 2,
    "lapsA": ["lap-1"],
    "lapsB": ["lap-2"],
    "xlim": [100.0, 200.0],
    "delta": true,
    "speed": true
  }
} -->
<div class="report-body">
  <h2>Turn 4 Analysis</h2>
  <p>Analysis text here.</p>
</div>
"""
    meta, state, body = report_parser.parse_report_content(raw)
    assert meta['title'] == 'Turn 4 Hairpin Analysis'
    assert meta['league'] == 'kartsim'
    assert meta['class_name'] == 'cadet'
    assert meta['date'] == '2026-08-21'
    assert meta['track'] == 'Clay Pigeon'
    assert meta['session_id'] == '18_09_practice'
    assert state == {
        'tab': 'map', 'sort': 'turn', 'turn': 2,
        'lapsA': ['lap-1'], 'lapsB': ['lap-2'],
        'xlim': [100.0, 200.0], 'delta': True, 'speed': True,
    }
    assert '<div class="report-body">' in body
    assert '<h2>Turn 4 Analysis</h2>' in body


def test_parse_report_content_formats_and_fallbacks() -> None:
    strict_cases: list[tuple[str, dict[str, Any], dict[str, Any], str]] = [
        (
            '<!-- {"title": "State Normalized", "league": "kartsim", "state": "not-a-dict"} -->\n<div>Body</div>\n',
            {'title': 'State Normalized', 'league': 'kartsim', 'state': 'not-a-dict'},
            {},
            '<div>Body</div>',
        ),
        (
            '<div>Plain HTML report without header</div>',
            {},
            {},
            '<div>Plain HTML report without header</div>',
        ),
        (
            '<!-- {not valid json} -->\n<p>Broken header</p>',
            {},
            {},
            '<!-- {not valid json} -->\n<p>Broken header</p>',
        ),
        (
            '---\n{"title": "Frontmatter Report", "track": "Whilton Mill"}\n---\n<div>Body</div>\n',
            {},
            {},
            '---\n{"title": "Frontmatter Report", "track": "Whilton Mill"}\n---\n<div>Body</div>\n',
        ),
        (
            '<script type="application/json" id="telemetry-report-data">\n'
            '{"title": "Embedded Script Report"}\n</script>\n<div>Body</div>\n',
            {},
            {},
            '<script type="application/json" id="telemetry-report-data">\n'
            '{"title": "Embedded Script Report"}\n</script>\n<div>Body</div>\n',
        ),
        (
            '<!--telemetry_report {"title": "Prefix Comment"} -->\n<p>Report content</p>\n',
            {},
            {},
            '<!--telemetry_report {"title": "Prefix Comment"} -->\n<p>Report content</p>\n',
        ),
        (
            '<!DOCTYPE html><html><head>\n'
            '  <!-- {"title": "Late Comment"} -->\n</head><body><p>Content</p></body></html>',
            {},
            {},
            '<!DOCTYPE html><html><head>\n'
            '  <!-- {"title": "Late Comment"} -->\n</head><body><p>Content</p></body></html>',
        ),
    ]
    for raw, expected_meta, expected_state, expected_body in strict_cases:
        meta, state, body = report_parser.parse_report_content(raw)
        assert meta == expected_meta
        assert state == expected_state
        assert body == expected_body


def test_resolve_and_load_report(tmp_path: Path) -> None:
    report_file = tmp_path / 'test_turn_report.html'
    report_file.write_text(
        '<!-- {"title": "Test Report", "league": "kartsim", '
        '"class_name": "x30", "date": "2026-05-10", "track": "Rowrah"} -->\n'
        '<p>Test content</p>',
        encoding='utf-8',
    )

    reports_dir = str(tmp_path)
    assert report_parser.resolve_report_path('test_turn_report', reports_dir=reports_dir) == str(report_file)
    assert report_parser.resolve_report_path('test_turn_report.html', reports_dir=reports_dir) == str(report_file)
    assert report_parser.resolve_report_path('non_existent', reports_dir=reports_dir) is None
    assert report_parser.resolve_report_path('../../../etc/passwd', reports_dir=reports_dir) is None
    assert report_parser.resolve_report_path('bad\x00name', reports_dir=reports_dir) is None

    loaded = report_parser.load_report('test_turn_report', reports_dir=reports_dir)
    assert loaded is not None
    meta, _, body = loaded
    assert meta['title'] == 'Test Report' and meta['track'] == 'Rowrah'
    assert '<p>Test content</p>' in body


def test_validate_report_content() -> None:
    with pytest.raises(ValueError, match='cannot be empty'):
        report_parser.validate_report_content('')
    with pytest.raises(ValueError, match='metadata could not be parsed'):
        report_parser.validate_report_content('<div>No metadata</div>')
    with pytest.raises(ValueError, match='missing required field'):
        report_parser.validate_report_content('<!-- {"title": "Only Title"} -->\n<p>Content</p>')

    valid_single = (
        '<!-- {"title": "Test", "league": "kartsim", "class_name": "cadet", '
        '"date": "2026-10-03", "track": "Whilton Mill"} -->\n<p>Content</p>'
    )
    assert report_parser.validate_report_content(valid_single)['track'] == 'Whilton Mill'

    valid_class_alias = (
        '<!-- {"title": "Alias", "league": "kartsim", "class": "cadet", '
        '"date": "2026-10-03", "track": "Whilton Mill"} -->\n<p>Content</p>'
    )
    assert report_parser.validate_report_content(valid_class_alias)['class'] == 'cadet'

    valid_multi = '<!-- {"title": "Multi", "track": "Lydd", "sessions": ["kartsim/cadet/2026-08-21/Lydd/1"]} -->\n<p>x</p>'  # noqa: E501
    assert report_parser.validate_report_content(valid_multi)['title'] == 'Multi'

    valid_multi_dict = '<!-- {"title": "Dict", "track": "Lydd", "sessions": [{"league": "kartsim"}]} -->\n<p>x</p>'
    assert report_parser.validate_report_content(valid_multi_dict)['title'] == 'Dict'

    for bad_sessions in ('"not-a-list"', '[""]', '[123]'):
        bad_report = f'<!-- {{"title": "Bad", "track": "Lydd", "sessions": {bad_sessions}}} -->\n<p>x</p>'
        with pytest.raises(ValueError, match='sessions'):
            report_parser.validate_report_content(bad_report)
