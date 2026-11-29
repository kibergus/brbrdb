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

import io
import json
from pathlib import Path
import time
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit
import uuid
import numpy as np
import pandas as pd
import pytest
from mcp.server.fastmcp import Image
from app import app
from mcp_server import server, image_tools, lap_tools, session_tools
import telemetry_brtc


def _download_npz_unauthenticated(npz_url: str) -> tuple[Any, Any]:
    parsed = urlsplit(npz_url)
    path_and_query = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
    client = app.test_client()
    resp = client.get(path_and_query, environ_base={"REMOTE_ADDR": "192.168.1.100"})
    assert resp.status_code == 200
    assert resp.headers.get("Content-Type") == "application/x-npz"
    assert resp.data[:4] == b"PK\x03\x04"
    npz = np.load(io.BytesIO(resp.data), allow_pickle=False)
    return resp, npz


def test_list_sessions_all() -> None:
    sessions = json.loads(server.list_sessions())
    assert isinstance(sessions, list)
    if sessions:
        s = sessions[0]
        required_keys = {
            "session_id", "date", "track", "league",
            "class_name", "session_type", "driver_names", "telemetry_channels"
        }
        assert required_keys.issubset(s.keys())
        assert isinstance(s["driver_names"], list)
        assert isinstance(s["telemetry_channels"], list)


def test_list_sessions_filtered_by_track() -> None:
    sessions = json.loads(server.list_sessions(track="Lydd"))
    assert isinstance(sessions, list)
    assert len(sessions) > 0
    for s in sessions:
        assert "lydd" in s["track"].lower()


def test_list_sessions_advertises_gps_channels(tmp_path: Path) -> None:
    cols = ['Record', 'Time', 'Latitude', 'Longitude', 'Altitude', 'x', 'z', 'Speed']
    with (
        patch('telemetry_store.list_driver_stems', return_value=['s1_alice']),
        patch('telemetry_store.read_session_header', return_value=(cols, 'Alice')),
    ):
        channels, drivers = session_tools.collect_session_telemetry_channels_and_drivers(
            tel_dir=str(tmp_path), session_id='s1', drivers=[],
        )
    assert channels == ['Latitude', 'Longitude', 'Altitude', 'x', 'z', 'Speed']
    assert drivers == ['Alice']


def test_list_sessions_filtered_by_driver() -> None:
    sessions = json.loads(server.list_sessions(driver_name="Alice"))
    assert isinstance(sessions, list)
    for s in sessions:
        assert any("alice" in d.lower() for d in s["driver_names"])


def test_get_track_info_success() -> None:
    info = server.get_track_info("Lydd")
    assert isinstance(info, dict)
    assert info["track_name"] == "Lydd"
    assert info["lap_length"] > 0
    assert isinstance(info["sector_end"], list)
    assert len(info["sector_end"]) > 0
    assert isinstance(info["turns"], list)
    assert len(info["turns"]) > 0
    assert "turn_end" not in info
    assert "center_line" not in info
    assert "geojson" not in info

    t1 = info["turns"][0]
    assert t1["turn_index"] == 0
    assert t1["name"] == "1"
    assert isinstance(t1["start"], float)
    assert isinstance(t1["apex"], list)
    assert isinstance(t1["end"], float)
    assert t1["start"] < t1["end"]
    if len(info["turns"]) > 1:
        assert info["turns"][1]["turn_index"] == 1

    info_with_geom = server.get_track_info("Lydd", include_geometry=True)
    assert "center_line" in info_with_geom
    assert len(info_with_geom["center_line"]) > 0
    assert "geojson" in info_with_geom
    assert len(info_with_geom["geojson"]) > 0


def test_get_track_info_invalid_track() -> None:
    with pytest.raises(ValueError, match="Track not found"):
        server.get_track_info("NonExistentTrack12345")


def test_get_telemetry_plot_success() -> None:
    result = server.get_telemetry_plot(
        laps=[
            ("2026-07-12", "Lydd", "18_54_practice", 23),
            ("2026-07-12", "Lydd", "18_54_practice", 25)
        ],
        start_m=12.0,
        end_m=120.0,
        channels=["Speed", "Throttle", "Brake", "Steering Angle", "Delta Time"]
    )
    assert isinstance(result, Image)
    img_bytes = result.data
    assert img_bytes is not None and img_bytes.startswith(b'\x89PNG\r\n\x1a\n')


def test_get_telemetry_plot_invalid_session() -> None:
    with pytest.raises(ValueError, match="Telemetry file not found"):
        server.get_telemetry_plot(
            laps=[("2026-07-12", "Lydd", "non_existent_session", 1)],
            start_m=0.0,
            end_m=100.0,
            channels=["Speed"]
        )


def test_get_telemetry_plot_invalid_channel() -> None:
    with pytest.raises(ValueError, match="Channel 'NonExistentChannel' not found"):
        server.get_telemetry_plot(
            laps=[("2026-07-12", "Lydd", "18_54_practice", 23)],
            start_m=12.0,
            end_m=120.0,
            channels=["NonExistentChannel"]
        )


def test_get_telemetry_plot_invalid_dist_range() -> None:
    with pytest.raises(ValueError, match="start_m must be strictly less than end_m"):
        server.get_telemetry_plot(
            laps=[("2026-07-12", "Lydd", "18_54_practice", 23)],
            start_m=120.0,
            end_m=12.0,
            channels=["Speed"]
        )


@pytest.mark.anyio
async def test_fastmcp_tool_registration() -> None:
    tools = await server.mcp.list_tools()
    tool_names = [t.name for t in tools]
    assert "list_sessions" in tool_names
    assert "get_track_info" in tool_names
    assert "get_telemetry_plot" in tool_names
    assert "get_telemetry_data" in tool_names
    assert "get_stats" in tool_names
    assert "get_aggregates" in tool_names
    assert "get_pace_summary" in tool_names
    assert "get_trajectory_plot" in tool_names
    assert "get_session_consistency_image" in tool_names


def test_get_telemetry_data_success_and_validation() -> None:
    data = server.get_telemetry_data(
        session_id="18_54_practice",
        track="Lydd",
        date="2026-07-12",
        channels=["Speed", "Throttle"],
        laps=[23],
        start_m=10.0,
        end_m=60.0,
    )
    assert "data" not in data
    assert data["schema"] == "brbr.telemetry_npz.v1"
    assert data["format"] == "npz"
    assert data["expires_in_s"] == 1800
    assert "npz_url" in data and "/api/telemetry/npz?token=" in data["npz_url"]
    assert "brbrtelemetry/1.0" in data["python_load_example"]
    assert len(json.dumps(data)) < 4096
    assert data["session_id"] == "18_54_practice"
    assert data["row_count"] > 0
    assert data["laps"] == [23]
    assert data["columns"] == ["Time", "Lap", "Lap Distance", "Speed", "Throttle"]

    resp, npz = _download_npz_unauthenticated(data["npz_url"])
    assert "attachment;" in (resp.headers.get("Content-Disposition") or "")
    assert resp.headers.get("ETag")
    assert "max-age=1800" in (resp.headers.get("Cache-Control") or "")
    meta = json.loads(str(npz["__meta__"]))
    assert meta["row_count"] == data["row_count"]
    assert meta["columns"] == data["columns"]
    assert meta["laps"] == [23]
    assert npz["Time"].dtype == np.float64
    assert npz["Lap"].dtype == np.int16
    assert npz["Lap Distance"].dtype == np.float32
    assert npz["Speed"].dtype == np.float32
    assert len(npz["Time"]) == data["row_count"]
    assert np.all(npz["Lap"] == 23)
    assert np.all((npz["Lap Distance"] >= 10.0 - 1e-3) & (npz["Lap Distance"] <= 60.0 + 1e-3))

    # Full multi-lap session receipt stays bounded (< 4 KB) with no inline arrays
    full_data = server.get_telemetry_data(
        session_id="18_54_practice",
        track="Lydd",
        date="2026-07-12",
    )
    assert "data" not in full_data
    assert len(json.dumps(full_data)) < 4096
    assert full_data["row_count"] > data["row_count"]
    assert len(full_data["laps"]) > 1
    _, full_npz = _download_npz_unauthenticated(full_data["npz_url"])
    assert json.loads(str(full_npz["__meta__"]))["row_count"] == full_data["row_count"]
    assert len(full_npz["Time"]) == full_data["row_count"]

    with pytest.raises(ValueError, match="start_m must be strictly less than end_m"):
        server.get_telemetry_data(
            session_id="18_54_practice",
            track="Lydd",
            date="2026-07-12",
            start_m=100.0,
            end_m=50.0,
        )

    with pytest.raises(ValueError, match="Channel 'UnknownChan' not found"):
        server.get_telemetry_data(
            session_id="18_54_practice",
            track="Lydd",
            date="2026-07-12",
            channels=["UnknownChan"],
        )


def test_get_stats_whole_lap() -> None:
    stats = json.loads(server.get_stats(track="Lydd", date="2026-07-12"))
    assert isinstance(stats, list)
    if stats:
        st = stats[0]
        assert "session_id" in st
        assert "lap" in st
        assert "time_s" in st
        assert "entry_speed_kmh" in st
        assert "exit_speed_kmh" in st


def test_get_stats_turn_index() -> None:
    stats = json.loads(server.get_stats(track="Lydd", date="2026-07-12", turn_index=0))
    assert isinstance(stats, list)
    if stats:
        st = stats[0]
        assert st["turn_index"] == 0
        assert "turn_name" in st
        assert "time_s" in st
        assert "apexes" in st
        assert isinstance(st["apexes"], list)
    assert json.loads(server.get_stats(track="Lydd", date="2026-07-12", turn_index=-1)) == []
    assert json.loads(server.get_stats(track="Lydd", date="2026-07-12", turn_index=999)) == []


def test_get_aggregates() -> None:
    aggs = server.get_aggregates(track="Lydd", date="2026-07-12")
    assert isinstance(aggs, dict)
    assert "overall" in aggs
    assert "lap_time_min_s" in aggs["overall"]


def test_get_pace_summary() -> None:
    pace = server.get_pace_summary(track="Lydd", date="2026-07-12")
    assert isinstance(pace, dict)
    assert set(pace.keys()) == {"fastest_driver", "drivers", "comparisons"}
    assert pace["fastest_driver"] in pace["drivers"]
    assert pace["comparisons"] == {}
    drv = pace["drivers"][pace["fastest_driver"]]
    assert "actual_best_s" in drv
    assert "theoretical_best_s" in drv
    assert "total_delta_s" in drv
    assert "turns" in drv
    assert isinstance(drv["turns"], list)
    if drv["turns"]:
        assert [t["turn_index"] for t in drv["turns"]] == list(range(len(drv["turns"])))


def test_get_trajectory_plot() -> None:
    for mode in ["lap", "pedals", "accel", "speed", "delta_t"]:
        res = server.get_trajectory_plot(
            laps=[
                ("2026-07-12", "Lydd", "18_54_practice", 23),
                ("2026-07-12", "Lydd", "18_54_practice", 15)
            ],
            color_mode=mode
        )
        assert isinstance(res, Image)
        img_bytes = res.data
        assert img_bytes is not None and img_bytes.startswith(b'\x89PNG\r\n\x1a\n')


def test_get_session_consistency_image() -> None:
    res = server.get_session_consistency_image(session_id="18_54_practice", track="Lydd", date="2026-07-12")
    assert isinstance(res, Image)
    img_bytes = res.data
    assert img_bytes is not None and img_bytes.startswith(b'\x89PNG\r\n\x1a\n')


def test_extract_raw_lap_data_with_outlap(tmp_path: Path) -> None:
    csv_content = """Format,RaceTools CSV
Driver name,Alexey

Time,Latitude,Longitude,Record,Lap,Lap Distance (m),Speed (km/h)
2026-09-12T11:02:00.000Z,50.934,0.907,1,1,117.2,30.0
2026-09-12T11:02:30.000Z,50.934,0.907,2,1,1040.0,75.0
2026-09-12T11:02:40.000Z,50.934,0.907,3,2,0.0,70.0
2026-09-12T11:03:28.409Z,50.934,0.907,4,2,1040.0,72.0
"""
    test_file = tmp_path / "outlap_extract_test.csv"
    test_file.write_text(csv_content)

    # Request normalized Lap 1 (flying lap 1, which corresponds to raw CSV Lap 2)
    data = image_tools.extract_raw_lap_data(str(test_file), [1], ["Speed (km/h)"])
    assert 1 in data
    assert len(data[1]['dist']) == 2
    assert data[1]['dist'] == [0.0, 1040.0]
    assert data[1]['Speed (km/h)'] == [70.0, 72.0]


VALID_REPORT_HEADER = """<!-- {
  "title": "Turn Analysis Test",
  "league": "kartsim",
  "class_name": "cadet",
  "date": "2026-08-21",
  "track": "Clay Pigeon"
} -->\n"""


def test_save_report_generates_uuid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('mcp_server.report_tools.get_reports_dir', lambda: str(tmp_path))
    content = f"{VALID_REPORT_HEADER}<div>Report Body</div>"

    res = server.save_report(content=content)
    assert res['status'] == 'success'
    report_id = res['report_id']
    # Check valid UUID
    assert str(uuid.UUID(report_id)) == report_id
    assert res['filename'] == f"{report_id}.html"
    assert res['url'] == f"https://brbrdb.brbrkitten.com/telemetry/report/{report_id}"

    # File exists
    saved_file = tmp_path / f"{report_id}.html"
    assert saved_file.exists()
    assert saved_file.read_text() == content


def test_save_report_validation_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('mcp_server.report_tools.get_reports_dir', lambda: str(tmp_path))

    # Missing metadata entirely
    with pytest.raises(ValueError, match="metadata could not be parsed"):
        server.save_report(content="<div>Report without metadata</div>")

    # Missing required metadata fields
    incomplete = '<!-- {"title": "Only Title"} -->\n<div>Body</div>'
    with pytest.raises(ValueError, match="missing required field"):
        server.save_report(content=incomplete)


def test_save_report_non_uuid_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('mcp_server.report_tools.get_reports_dir', lambda: str(tmp_path))
    with pytest.raises(ValueError, match="must be a valid UUID"):
        server.save_report(content=f"{VALID_REPORT_HEADER}<div>Test</div>", report_id="my_cool_report")


def test_read_report_and_lines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('mcp_server.report_tools.get_reports_dir', lambda: str(tmp_path))
    content = f"{VALID_REPORT_HEADER}Line 1\nLine 2\nLine 3\nLine 4\nLine 5\n"

    res = server.save_report(content=content)
    report_id = res['report_id']

    # Full read
    full = server.read_report(report_id)
    assert full == content

    # Line slice
    sliced = server.read_report(report_id, start_line=1, end_line=2)
    assert "Turn Analysis Test" in sliced


def test_edit_report_success_and_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('mcp_server.report_tools.get_reports_dir', lambda: str(tmp_path))
    content = f"{VALID_REPORT_HEADER}Line 1\nTarget line here\nLine 3\n"

    res = server.save_report(content=content)
    report_id = res['report_id']

    # Edit target content
    edit_msg = server.edit_report(
        report_id=report_id,
        target_content="Target line here",
        replacement_content="Replaced line here"
    )
    assert "updated successfully" in edit_msg

    updated = server.read_report(report_id)
    assert "Replaced line here" in updated
    assert "Target line here" not in updated

    # Non-UUID error
    with pytest.raises(ValueError, match="must be a valid UUID"):
        server.edit_report(
            report_id="bad_name",
            target_content="foo",
            replacement_content="bar"
        )

    # Missing target content error
    with pytest.raises(ValueError, match="Target content not found"):
        server.edit_report(
            report_id=report_id,
            target_content="nonexistent text",
            replacement_content="new text"
        )

    # Edit that breaks required metadata
    with pytest.raises(ValueError, match="missing required field"):
        server.edit_report(
            report_id=report_id,
            target_content='"Clay Pigeon"',
            replacement_content='""'
        )


def test_report_author_permissions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('mcp_server.report_tools.get_reports_dir', lambda: str(tmp_path))

    # User A creates report
    monkeypatch.setattr('auth.get_current_author', lambda: ("user-a-key", "User A"))
    res = server.save_report(content=f"{VALID_REPORT_HEADER}<div>Author A Report</div>")
    report_id = res['report_id']

    # User A can edit it
    server.edit_report(
        report_id=report_id,
        target_content="Author A Report",
        replacement_content="Author A Report (v2)"
    )

    # User B attempts to edit User A's report
    monkeypatch.setattr('auth.get_current_author', lambda: ("user-b-key", "User B"))
    with pytest.raises(PermissionError, match="only the report author can edit"):
        server.edit_report(
            report_id=report_id,
            target_content="Author A Report (v2)",
            replacement_content="Hijacked"
        )

    # User B also cannot overwrite it with save_report
    with pytest.raises(PermissionError, match="only the report author can edit"):
        server.save_report(
            content=f"{VALID_REPORT_HEADER}<div>Overwritten</div>",
            report_id=report_id
        )


def test_report_manage_permission_guidance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('mcp_server.report_tools.get_reports_dir', lambda: str(tmp_path))
    monkeypatch.setattr('mcp_server.report_tools.has_request_context', lambda: True)
    monkeypatch.setattr('auth.get_current_acl', lambda: {'permissions': []})

    with pytest.raises(PermissionError, match="does not have permission to manage reports") as exc_info:
        server.save_report(content=f"{VALID_REPORT_HEADER}<div>Denied Report</div>")

    assert "Guidance for agent:" in str(exc_info.value)
    assert "Antigravity UI" in str(exc_info.value)


def test_parse_lap_spec_formats() -> None:
    assert image_tools.parse_lap_spec(("2026-07-12", "Lydd", "18_54_practice", 23)) == (
        "2026-07-12", "Lydd", "18_54_practice", 23, None
    )
    assert image_tools.parse_lap_spec(("2026-11-05", "Whilton Mill", "18_43_practice", 25, "Coach")) == (
        "2026-11-05", "Whilton Mill", "18_43_practice", 25, "Coach"
    )
    assert image_tools.parse_lap_spec({
        "date": "2026-11-05",
        "track": "Whilton Mill",
        "session_id": "18_43_practice",
        "lap": 12,
        "driver_name": "Katia"
    }) == ("2026-11-05", "Whilton Mill", "18_43_practice", 12, "Katia")
    assert image_tools.parse_lap_spec({
        "date": "2026-11-05",
        "track": "Whilton Mill",
        "session_id": "18_43_practice",
        "lap_number": 15,
        "driver": "Coach"
    }) == ("2026-11-05", "Whilton Mill", "18_43_practice", 15, "Coach")

    with pytest.raises(ValueError, match="missing 'lap'"):
        image_tools.parse_lap_spec({"date": "2026-11-05", "track": "Lydd", "session_id": "s1"})

    with pytest.raises(ValueError, match="missing required key"):
        image_tools.parse_lap_spec({"date": "2026-11-05", "lap": 5})


def test_multi_driver_lap_selection_and_plots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tel_dir = tmp_path / "telemetry"
    tel_dir.mkdir()

    coach_csv = tel_dir / "18_43_practice_coach.csv"
    coach_csv.write_text(
        "Format,RaceTools CSV\n"
        "Driver name,KartSim Coach RS\n\n"
        "Time,Latitude,Longitude,Record,Lap,Lap Distance (m),Speed,Throttle,Brake\n"
        "10.0,52.275,-1.095,1,1,0.0,20.0,100.0,0.0\n"
        "15.0,52.276,-1.094,2,1,100.0,25.0,100.0,0.0\n"
    )

    student_csv = tel_dir / "18_43_practice_katia.csv"
    student_csv.write_text(
        "Format,RaceTools CSV\n"
        "Driver name,Katia Guseinova\n\n"
        "Time,Latitude,Longitude,Record,Lap,Lap Distance (m),Speed,Throttle,Brake\n"
        "10.0,52.275,-1.095,1,1,0.0,18.0,80.0,0.0\n"
        "16.0,52.276,-1.094,2,1,100.0,22.0,90.0,10.0\n"
    )

    class DummySession:
        meeting_dir = str(tmp_path)
        session_id = "18_43_practice"
        league = "kartsim"
        class_name = ["cadet"]
        date = "2026-11-05"
        track_name = "Whilton Mill"

    monkeypatch.setattr("race_db.RaceDB.find_sessions", lambda self, **kwargs: [DummySession()])

    resolved_coach = image_tools.find_telemetry_csv(
        "18_43_practice", "Whilton Mill", "2026-11-05", driver_name="kartsim coach rs"
    )
    resolved_katia = image_tools.find_telemetry_csv(
        "18_43_practice", "Whilton Mill", "2026-11-05", driver_name="Katia Guseinova"
    )
    assert resolved_coach == str(coach_csv)
    assert resolved_katia == str(student_csv)

    # Partial/substring names must NOT match (full driver name required)
    with pytest.raises(ValueError, match="Available drivers: \\['KartSim Coach RS', 'Katia Guseinova'\\]"):
        image_tools.find_telemetry_csv(
            "18_43_practice", "Whilton Mill", "2026-11-05", driver_name="Coach"
        )

    captured_labels: dict[int | str, str] = {}
    orig_render = image_tools.render_stacked_telemetry_plot

    def spy_render(*args: object, **kwargs: object) -> str:
        lbls = kwargs.get("labels")
        if isinstance(lbls, dict):
            captured_labels.update(lbls)
        return orig_render(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(image_tools, "render_stacked_telemetry_plot", spy_render)

    tel_img = server.get_telemetry_plot(
        laps=[
            ("2026-11-05", "Whilton Mill", "18_43_practice", 1, "KartSim Coach RS"),
            {
                "date": "2026-11-05",
                "track": "Whilton Mill",
                "session_id": "18_43_practice",
                "lap": 1,
                "driver_name": "Katia Guseinova"
            }
        ],
        start_m=0.0,
        end_m=100.0,
        channels=["Speed", "Delta Time"]
    )
    assert isinstance(tel_img, Image)
    assert tel_img.data is not None and tel_img.data.startswith(b'\x89PNG\r\n\x1a\n')
    label_vals = list(captured_labels.values())
    assert "KartSim Coach RS - Lap 1 (18_43_practice)" in label_vals
    assert "Katia Guseinova - Lap 1 (18_43_practice)" in label_vals

    traj_img = server.get_trajectory_plot(
        laps=[
            ("2026-11-05", "Whilton Mill", "18_43_practice", 1, "KartSim Coach RS"),
            {
                "date": "2026-11-05",
                "track": "Whilton Mill",
                "session_id": "18_43_practice",
                "lap": 1,
                "driver_name": "Katia Guseinova"
            }
        ],
        start_m=0.0,
        end_m=100.0,
        color_mode="delta_t"
    )
    assert isinstance(traj_img, Image)
    assert traj_img.data is not None and traj_img.data.startswith(b'\x89PNG\r\n\x1a\n')


def test_get_pace_summary_multi_driver_and_reference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tel_dir = tmp_path / "telemetry"
    tel_dir.mkdir()

    coach_csv = tel_dir / "18_43_practice_coach.csv"
    coach_csv.write_text(
        "Format,RaceTools CSV\n"
        "Driver name,KartSim Coach RS\n\n"
        "Time,Latitude,Longitude,Record,Lap,Lap Distance (m),Speed\n"
        "2026-11-05T18:43:00.000Z,52.275,-1.095,1,1,0.0,22.0\n"
        "2026-11-05T18:43:02.500Z,52.275,-1.095,2,1,50.0,18.0\n"
        "2026-11-05T18:43:05.000Z,52.275,-1.095,3,1,100.0,24.0\n"
        "2026-11-05T18:43:10.000Z,52.275,-1.095,4,1,200.0,25.0\n"
        "2026-11-05T18:43:10.000Z,52.275,-1.095,5,2,0.0,22.0\n"
        "2026-11-05T18:43:12.400Z,52.275,-1.095,6,2,50.0,19.0\n"
        "2026-11-05T18:43:14.800Z,52.275,-1.095,7,2,100.0,24.5\n"
        "2026-11-05T18:43:19.500Z,52.275,-1.095,8,2,200.0,25.5\n"
    )

    student_csv = tel_dir / "18_43_practice_katia.csv"
    student_csv.write_text(
        "Format,RaceTools CSV\n"
        "Driver name,Katia Guseinova\n\n"
        "Time,Latitude,Longitude,Record,Lap,Lap Distance (m),Speed\n"
        "2026-11-05T18:43:00.000Z,52.275,-1.095,1,1,0.0,20.0\n"
        "2026-11-05T18:43:02.800Z,52.275,-1.095,2,1,50.0,15.0\n"
        "2026-11-05T18:43:05.600Z,52.275,-1.095,3,1,100.0,21.0\n"
        "2026-11-05T18:43:11.200Z,52.275,-1.095,4,1,200.0,23.0\n"
        "2026-11-05T18:43:11.200Z,52.275,-1.095,5,2,0.0,20.5\n"
        "2026-11-05T18:43:13.900Z,52.275,-1.095,6,2,50.0,15.5\n"
        "2026-11-05T18:43:16.600Z,52.275,-1.095,7,2,100.0,21.5\n"
        "2026-11-05T18:43:22.000Z,52.275,-1.095,8,2,200.0,23.5\n"
    )

    class DummySession:
        meeting_dir = str(tmp_path)
        meeting_folder = "2026-11-05_whilton"
        session_id = "18_43_practice"
        league = "kartsim"
        class_name = ["cadet"]
        date = "2026-11-05"
        track_name = "Whilton Mill"

    mock_track = {
        "lap_length": 200.0,
        "sector_end": [100.0, 200.0],
        "turns": [
            {"name": "Christmas", "start": 0.0, "apex": [50.0], "end": 100.0},
            {"name": "The Boot", "start": 100.0, "apex": [150.0], "end": 200.0},
        ]
    }

    monkeypatch.setattr("race_db.RaceDB.find_sessions", lambda self, **kwargs: [DummySession()])
    monkeypatch.setattr("race_db.RaceDB.get_track", lambda self, track: mock_track)
    monkeypatch.setattr(
        "race_db.RaceDB.get_session_drivers",
        lambda self, sid, mf=None: ["KartSim Coach RS", "Katia Guseinova"]
    )
    monkeypatch.setattr("race_db.RaceDB.load", lambda self, **kwargs: pd.DataFrame())
    monkeypatch.setattr(lap_tools, "is_lap_valid", lambda dists, turns, length: True)

    # 1. Explicit cross-driver comparison using case-insensitive full driver names
    cross = server.get_pace_summary(
        track="Whilton Mill",
        date="2026-11-05",
        session_id="18_43_practice",
        driver_name="katia guseinova",
        reference_driver_name="kartsim coach rs"
    )
    assert set(cross.keys()) == {"fastest_driver", "drivers", "comparisons"}
    assert cross["fastest_driver"] == "Katia Guseinova"
    assert list(cross["drivers"].keys()) == ["Katia Guseinova"]
    assert cross["drivers"]["Katia Guseinova"]["actual_best_session"] == "18_43_practice_katia_guseinova"
    assert [t["name"] for t in cross["drivers"]["Katia Guseinova"]["turns"]] == ["Christmas", "The Boot"]
    assert list(cross["comparisons"].keys()) == ["Katia Guseinova"]
    comp = cross["comparisons"]["Katia Guseinova"]
    assert comp["driver_name"] == "Katia Guseinova"
    assert comp["reference_driver_name"] == "KartSim Coach RS"
    assert comp["driver_best_lap"]["lap_number"] == 2
    assert comp["driver_best_lap"]["lap_time_s"] == pytest.approx(10.8, abs=0.01)
    assert comp["reference_best_lap"]["lap_number"] == 2
    assert comp["reference_best_lap"]["lap_time_s"] == pytest.approx(9.5, abs=0.01)
    assert comp["total_best_lap_gap_s"] == pytest.approx(1.3, abs=0.01)
    assert len(comp["turn_comparison"]) == 2
    assert {tc["turn_index"] for tc in comp["turn_comparison"]} == {0, 1}
    assert [
        tc["turn_name"] for tc in sorted(comp["turn_comparison"], key=lambda x: x["turn_index"])
    ] == ["Christmas", "The Boot"]
    for tc in comp["turn_comparison"]:
        assert tc["best_lap_delta_s"] > 0
        assert tc["median_delta_s"] > 0
        assert tc["vmin_delta_kmh"] < 0

    # Partial/substring driver_name must not match
    with pytest.raises(ValueError, match="No valid telemetry data found"):
        server.get_pace_summary(
            track="Whilton Mill",
            date="2026-11-05",
            session_id="18_43_practice",
            driver_name="Katia"
        )

    # 2. Explicit reference_lap selection
    cross_lap1 = server.get_pace_summary(
        track="Whilton Mill",
        date="2026-11-05",
        session_id="18_43_practice",
        driver_name="Katia Guseinova",
        reference_driver_name="KartSim Coach RS",
        reference_lap=1
    )
    assert set(cross_lap1.keys()) == {"fastest_driver", "drivers", "comparisons"}
    assert cross_lap1["comparisons"]["Katia Guseinova"]["reference_best_lap"]["lap_number"] == 1
    assert (
        cross_lap1["comparisons"]["Katia Guseinova"]["reference_best_lap"]["lap_time_s"]
        == pytest.approx(10.0, abs=0.01)
    )

    # 3. Omitting driver_name on a multi-driver session returns per-driver breakdown + comparisons without root hoisting
    multi = server.get_pace_summary(
        track="Whilton Mill",
        date="2026-11-05",
        session_id="18_43_practice"
    )
    assert set(multi.keys()) == {"fastest_driver", "drivers", "comparisons"}
    assert list(multi["drivers"].keys()) == ["KartSim Coach RS", "Katia Guseinova"]
    for d_name, d_summary in multi["drivers"].items():
        assert d_summary["driver_name"] == d_name
    assert multi["fastest_driver"] == "KartSim Coach RS"
    assert multi["drivers"]["KartSim Coach RS"]["actual_best_session"] == "18_43_practice_kartsim_coach_rs"
    assert multi["drivers"]["Katia Guseinova"]["actual_best_session"] == "18_43_practice_katia_guseinova"
    assert list(multi["comparisons"].keys()) == ["Katia Guseinova"]
    assert multi["comparisons"]["Katia Guseinova"]["total_best_lap_gap_s"] == pytest.approx(1.3, abs=0.01)
    assert [t["name"] for t in multi["drivers"]["Katia Guseinova"]["turns"]] == ["Christmas", "The Boot"]

    # 4. Omitting driver_name with explicit reference_driver_name compares all non-reference drivers
    all_vs_ref = server.get_pace_summary(
        track="Whilton Mill",
        date="2026-11-05",
        session_id="18_43_practice",
        reference_driver_name="KartSim Coach RS"
    )
    assert set(all_vs_ref.keys()) == {"fastest_driver", "drivers", "comparisons"}
    assert list(all_vs_ref["drivers"].keys()) == ["KartSim Coach RS", "Katia Guseinova"]
    assert list(all_vs_ref["comparisons"].keys()) == ["Katia Guseinova"]

    # Omitting both driver_name and reference_driver_name with reference_lap raises ValueError
    with pytest.raises(ValueError, match="Multiple drivers found"):
        server.get_pace_summary(
            track="Whilton Mill",
            date="2026-11-05",
            session_id="18_43_practice",
            reference_lap=1
        )


def test_long_pit_wait_lap_marked_invalid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tel_dir = tmp_path / "telemetry"
    tel_dir.mkdir()

    # Lap 1: 10s, Lap 2: 11s, Lap 3: 500s (> 10x median of ~11s)
    csv_file = tel_dir / "18_43_practice_coach.csv"
    csv_file.write_text(
        "Format,RaceTools CSV\n"
        "Driver name,KartSim Coach RS\n\n"
        "Time,Latitude,Longitude,Record,Lap,Lap Distance (m),Speed\n"
        "2026-11-05T18:43:00.000Z,52.275,-1.095,1,1,0.0,20.0\n"
        "2026-11-05T18:43:10.000Z,52.275,-1.095,2,1,200.0,22.0\n"
        "2026-11-05T18:43:10.000Z,52.275,-1.095,3,2,0.0,20.0\n"
        "2026-11-05T18:43:21.000Z,52.275,-1.095,4,2,200.0,22.0\n"
        "2026-11-05T18:43:21.000Z,52.275,-1.095,5,3,0.0,20.0\n"
        "2026-11-05T18:51:41.000Z,52.275,-1.095,6,3,200.0,22.0\n"
    )

    class DummySession:
        meeting_dir = str(tmp_path)
        meeting_folder = "2026-11-05_whilton"
        session_id = "18_43_practice"
        league = "kartsim"
        class_name = ["cadet"]
        date = "2026-11-05"
        track_name = "Whilton Mill"

    mock_track = {
        "lap_length": 200.0,
        "sector_end": [100.0, 200.0],
        "turns": [{"name": "Christmas", "start": 0.0, "apex": [50.0], "end": 100.0}]
    }

    monkeypatch.setattr("race_db.RaceDB.find_sessions", lambda self, **kwargs: [DummySession()])
    monkeypatch.setattr("race_db.RaceDB.get_track", lambda self, track: mock_track)
    monkeypatch.setattr("race_db.RaceDB.get_session_drivers", lambda self, sid, mf=None: ["KartSim Coach RS"])
    monkeypatch.setattr("race_db.RaceDB.load", lambda self, **kwargs: pd.DataFrame())
    monkeypatch.setattr(lap_tools, "is_lap_valid", lambda dists, turns, length: True)

    stats = json.loads(server.get_stats(track="Whilton Mill", date="2026-11-05", session_id="18_43_practice"))
    lap_nums = [s["lap"] for s in stats]
    assert lap_nums == [1, 2]
    assert 3 not in lap_nums


def test_get_telemetry_data_raw_aux_stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tel_dir = tmp_path / "telemetry"
    tel_dir.mkdir()

    # Primary GPS stream at 25 Hz over 2.0 seconds (Lap 1: 0..1s -> 0..25m, Lap 2: 1..2s -> 0..30m)
    n_prim = 51
    prim_ts = 1000.0 + np.arange(n_prim, dtype=np.float64) * 0.04  # 25 Hz
    prim_lap = np.where(prim_ts < 1001.0, 1.0, 2.0)
    prim_dist = np.where(
        prim_ts < 1001.0,
        (prim_ts - 1000.0) * 25.0,
        (prim_ts - 1001.0) * 30.0,
    )
    prim_speed = np.where(prim_ts < 1001.0, 90.0, 108.0)

    prim_path = tel_dir / "10_00_practice_kibergus.primary.brtc"
    telemetry_brtc.write_brtc(
        str(prim_path),
        columns={
            "Time": prim_ts - 1000.0,
            "Latitude": np.full(n_prim, 51.3, dtype=np.float64),
            "Longitude": np.full(n_prim, 0.5, dtype=np.float64),
            "Lap": prim_lap,
            "Lap Distance": prim_dist,
            "Speed": prim_speed / 3.6,
        },
        metadata={
            "Format": "RaceTools CSV",
            "Driver name": "kibergus",
            "driver_name": "kibergus",
            "session_start_date": "2026-04-12",
            "aux_streams": ["spikerbit"],
        },
    )

    # Auxiliary EEG stream at 500 Hz over the same 2.0 seconds (1001 samples)
    n_aux = 1001
    aux_ts = 1000.0 + np.arange(n_aux, dtype=np.float64) * 0.002  # 500 Hz
    # 10 Hz alpha wave + 6 Hz theta wave
    eeg_signal = 15.0 * np.sin(2.0 * np.pi * 10.0 * (aux_ts - 1000.0)) + 8.0 * np.cos(
        2.0 * np.pi * 6.0 * (aux_ts - 1000.0)
    )

    aux_path = tel_dir / "10_00_practice_kibergus.aux.spikerbit.brtc"
    telemetry_brtc.write_brtc(
        str(aux_path),
        columns={
            "Time": aux_ts - 1000.0,
            "EEG": eeg_signal,
        },
        metadata={
            "stream_name": "spikerbit",
            "session_start_date": "2026-04-12",
            "sample_rate_hz": 500.0,
        },
    )

    class DummyAuxSession:
        meeting_dir = str(tmp_path)
        meeting_folder = "2026-04-12_buckmore"
        session_id = "10_00_practice"
        league = "kartsim"
        class_name = ["senior"]
        date = "2026-04-12"
        track_name = "Buckmore Park"
        short_name = "Practice"
        session_name = "Practice"

    monkeypatch.setattr("race_db.RaceDB.find_sessions", lambda self, **kwargs: [DummyAuxSession()])
    monkeypatch.setattr("race_db.RaceDB.get_session_drivers", lambda self, sid, mf: ["kibergus"])
    monkeypatch.setattr(
        "race_db.RaceDB.get_track",
        lambda self, track: {"lap_length": 24.0, "sector_end": [24.0], "turns": []},
    )
    monkeypatch.setattr("race_db.RaceDB.load", lambda self, **kwargs: pd.DataFrame())

    listed = json.loads(server.list_sessions(track="Buckmore Park", date="2026-04-12"))
    assert len(listed) == 1
    assert listed[0]["aux_streams"]["spikerbit"]["channels"] == ["EEG"]
    assert listed[0]["aux_streams"]["spikerbit"]["sample_rate_hz"] == pytest.approx(500.0, rel=0.02)
    assert listed[0]["aux_streams"]["spikerbit"]["row_count"] == n_aux

    # Normalized Lap 1 corresponds to flying raw Lap 2 (30 m/s over 1.0..2.0s)
    res = server.get_telemetry_data(
        session_id="10_00_practice",
        track="Buckmore Park",
        date="2026-04-12",
        laps=[1],
        start_m=6.0,
        end_m=24.0,
        raw_aux_stream="spikerbit",
    )

    assert "data" not in res
    assert res["raw_aux_stream"] == "spikerbit"
    assert len(json.dumps(res)) < 4096
    assert res["sample_rate_hz"] == pytest.approx(500.0, rel=0.02)
    # 6.0m..24.0m at 30 m/s = 0.6s -> ~300 samples at 500 Hz (far denser than 25 Hz GPS!)
    assert 295 <= res["row_count"] <= 305
    assert "EEG" in res["columns"]
    assert "Lap" in res["columns"]
    assert "Lap Distance" in res["columns"]

    _, npz = _download_npz_unauthenticated(res["npz_url"])
    assert json.loads(str(npz["__meta__"]))["raw_aux_stream"] == "spikerbit"
    assert npz["Time"].dtype == np.float64
    assert np.allclose(np.diff(npz["Time"][:5]), 0.002, atol=1e-9)
    assert npz["EEG"].dtype == np.float32
    assert np.all(npz["Lap"] == 1)
    assert np.all((npz["Lap Distance"] >= 6.0 - 1e-3) & (npz["Lap Distance"] <= 24.0 + 1e-3))

    # Requesting a missing auxiliary stream lists available streams clearly
    with pytest.raises(ValueError, match="spikerbit"):
        server.get_telemetry_data(
            session_id="10_00_practice",
            track="Buckmore Park",
            date="2026-04-12",
            raw_aux_stream="nonexistent_sensor",
        )


def test_telemetry_npz_dtypes_precision_and_security(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tel_dir = tmp_path / "telemetry"
    tel_dir.mkdir()

    # High session timestamp around t = 60627.0s (where float32 ULP is ~7.8 ms, corrupting 10 ms 100 Hz steps)
    n = 10
    ts = 60627.0 + np.arange(n, dtype=np.float64) * 0.01
    laps_col = np.array([np.nan, np.nan, 1.0, 1.0, 1.0, 1.0, 2.0, 2.0, 2.0, 2.0], dtype=np.float64)
    dist_col = np.linspace(0.0, 9.0, n, dtype=np.float64)
    lat_col = 34.87123456 + np.arange(n, dtype=np.float64) * 1e-6
    lon_col = -118.26456789 - np.arange(n, dtype=np.float64) * 1e-6
    speed_mps = np.array([10.0, np.nan, 20.0, 25.0, 30.0, 30.0, 28.0, 26.0, 24.0, 22.0], dtype=np.float64)
    x_col = np.linspace(-15.0, 15.0, n, dtype=np.float64)
    z_col = np.linspace(100.0, 130.0, n, dtype=np.float64)
    eeg_col = np.array([500.0, 510.0, np.nan, 520.0, 530.0, 540.0, 550.0, 560.0, 570.0, 580.0], dtype=np.float64)

    prim_path = tel_dir / "18_06_practice_alexey.primary.brtc"
    telemetry_brtc.write_brtc(
        str(prim_path),
        columns={
            "Time": ts,
            "Latitude": lat_col,
            "Longitude": lon_col,
            "Lap": laps_col,
            "Lap Distance": dist_col,
            "Speed": speed_mps,
            "x": x_col,
            "z": z_col,
            "EEG": eeg_col,
        },
        metadata={
            "Format": "RaceTools CSV",
            "Driver name": "Alexey Guseynov",
            "driver_name": "Alexey Guseynov",
            "session_start_date": "2026-11-16",
            "camera_projection": {"vfov_deg": 50.0, "resolution_px": [1920, 1080]},
        },
        preferred_scales={
            "Time": 1e-4,
            "Latitude": 1e-7,
            "Longitude": 1e-7,
            "Speed": 1e-3,
            "EEG": 1.0,
        },
    )

    # Auxiliary 500 Hz stream starting 0.2s before primary GPS lock (so early aux rows have missing Lap -> -1)
    aux_ts = np.concatenate([
        np.array([60626.800, 60626.802], dtype=np.float64),
        60627.0 + np.arange(6, dtype=np.float64) * 0.002,
    ])
    aux_path = tel_dir / "18_06_practice_alexey.aux.spikerbit.brtc"
    telemetry_brtc.write_brtc(
        str(aux_path),
        columns={
            "Time": aux_ts,
            "EEG": np.linspace(400.0, 470.0, aux_ts.size, dtype=np.float64),
        },
        metadata={
            "stream_name": "spikerbit",
            "session_start_date": "2026-11-16",
            "sample_rate_hz": 500.0,
        },
        preferred_scales={"Time": 1e-4, "EEG": 1.0},
    )

    class DummyPrecisionSession:
        meeting_dir = str(tmp_path)
        meeting_folder = "2026_11_16_willow"
        session_id = "18_06_practice"
        league = "kartsim"
        class_name = ["senior"]
        date = "2026-11-16"
        track_name = "Willow Springs Reverse"
        camera_projection = {"vfov_deg": 50.0, "resolution_px": [1920, 1080]}

    monkeypatch.setattr("race_db.RaceDB.find_sessions", lambda self, **kwargs: [DummyPrecisionSession()])
    monkeypatch.setattr(
        "race_db.RaceDB.get_track",
        lambda self, track: {"lap_length": 1000.0, "sector_end": [1000.0], "turns": []},
    )
    monkeypatch.setattr("race_db.RaceDB.load", lambda self, **kwargs: pd.DataFrame())
    monkeypatch.setenv("BRBRDB_HMAC_SECRET", "unit-test-hmac-secret-999")
    monkeypatch.setenv("BRBRDB_PUBLIC_BASE_URL", "https://telemetry.example.org/")

    client = app.test_client()
    valid_key = "ba9d82ef-9d53-4a46-81fa-72c6da096ba5"
    mcp_resp = client.post(
        "/api/mcp",
        headers={
            "X-API-Key": valid_key,
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "ignored.example.org",
        },
        json={
            "jsonrpc": "2.0",
            "id": 77,
            "method": "tools/call",
            "params": {
                "name": "get_telemetry_data",
                "arguments": {
                    "session_id": "18_06_practice",
                    "track": "Willow Springs Reverse",
                    "date": "2026-11-16",
                    "channels": ["Latitude", "Longitude", "Speed", "x", "z", "EEG"],
                },
            },
        },
        environ_base={"REMOTE_ADDR": "192.168.1.100"},
    )
    assert mcp_resp.status_code == 200
    result = json.loads(mcp_resp.get_json()["result"]["content"][0]["text"])

    # 1. No API key leakage and BRBRDB_PUBLIC_BASE_URL honored
    assert "data" not in result
    assert valid_key not in result["npz_url"]
    assert result["npz_url"].startswith("https://telemetry.example.org/api/telemetry/npz?token=")
    assert result["camera_projection"] == {"vfov_deg": 50.0, "resolution_px": [1920, 1080]}
    assert result["dtypes"]["Time"] == "float64"
    assert result["dtypes"]["Latitude"] == "float64"
    assert result["dtypes"]["Longitude"] == "float64"
    assert result["dtypes"]["Lap"] == "int16"
    assert result["dtypes"]["default"] == "float32"

    # 2. Stateless round-trip download without cookies or API keys (repeatable across multiple calls)
    _, npz1 = _download_npz_unauthenticated(result["npz_url"])
    _, npz2 = _download_npz_unauthenticated(result["npz_url"])
    assert not Path("/tmp/brbrdb_npz_cache").exists()
    assert np.array_equal(npz1["Time"], npz2["Time"])

    # 3. Dtype & precision checks (100 Hz primary + 500 Hz aux + direct None Lap packing)
    assert npz1["Time"].dtype == np.float64
    assert np.allclose(np.diff(npz1["Time"][:3]), [0.01, 0.01], atol=1e-9)
    assert npz1["Lap"].dtype == np.int16
    assert npz1["Latitude"].dtype == np.float64
    assert npz1["Longitude"].dtype == np.float64
    assert np.allclose(np.diff(npz1["Latitude"][:3]), [1e-6, 1e-6], atol=2e-7)
    assert npz1["Speed"].dtype == np.float32
    assert npz1["EEG"].dtype == np.float32
    assert npz1["x"].dtype == np.float32
    assert npz1["z"].dtype == np.float32
    assert npz1["Lap Distance"].dtype == np.float32
    assert float(npz1["Speed"][0]) == pytest.approx(36.0, abs=0.05)  # 10 m/s -> 36 km/h
    assert np.isnan(npz1["Speed"][1])
    assert np.isnan(npz1["EEG"][2])
    meta_loaded = json.loads(str(npz1["__meta__"]))
    assert meta_loaded["camera_projection"] == {"vfov_deg": 50.0, "resolution_px": [1920, 1080]}
    assert meta_loaded["row_count"] == n

    aux_res = server.get_telemetry_data(
        session_id="18_06_practice",
        track="Willow Springs Reverse",
        date="2026-11-16",
        raw_aux_stream="spikerbit",
    )
    _, aux_npz = _download_npz_unauthenticated(aux_res["npz_url"])
    assert aux_npz["Time"].dtype == np.float64
    assert np.allclose(np.diff(aux_npz["Time"][2:5]), [0.002, 0.002], atol=1e-9)
    assert aux_npz["Lap"].dtype == np.int16
    assert aux_npz["Lap"][0] == -1 and aux_npz["Lap"][1] == -1
    assert aux_npz["Lap"][2] >= 1

    packed_direct = session_tools.pack_telemetry_npz(
        {"schema": "brbr.telemetry_npz.v1", "row_count": 3},
        {"Time": [60627.0, 60627.01, 60627.02], "Lap": [None, 1, 2], "Speed": [None, 50.0, 55.0]},
    )
    direct_npz = np.load(io.BytesIO(packed_direct), allow_pickle=False)
    assert direct_npz["Lap"].dtype == np.int16
    assert list(direct_npz["Lap"]) == [-1, 1, 2]
    assert np.isnan(direct_npz["Speed"][0])

    # 4. X-Forwarded-Proto / X-Forwarded-Host fallback when BRBRDB_PUBLIC_BASE_URL is unset
    monkeypatch.delenv("BRBRDB_PUBLIC_BASE_URL", raising=False)
    mcp_resp_fwd = client.post(
        "/api/mcp",
        headers={
            "X-API-Key": valid_key,
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "proxy.brbrkitten.com",
        },
        json={
            "jsonrpc": "2.0",
            "id": 78,
            "method": "tools/call",
            "params": {
                "name": "get_telemetry_data",
                "arguments": {
                    "session_id": "18_06_practice",
                    "track": "Willow Springs Reverse",
                    "date": "2026-11-16",
                    "channels": ["Speed"],
                },
            },
        },
        environ_base={"REMOTE_ADDR": "192.168.1.100"},
    )
    res_fwd = json.loads(mcp_resp_fwd.get_json()["result"]["content"][0]["text"])
    assert res_fwd["npz_url"].startswith("https://proxy.brbrkitten.com/api/telemetry/npz?token=")

    # 5. Token security: missing, tampered signature, tampered payload, and expired exp -> 403 Forbidden
    resp_missing = client.get("/api/telemetry/npz", environ_base={"REMOTE_ADDR": "192.168.1.100"})
    assert resp_missing.status_code == 403

    token_str = result["npz_url"].split("token=", 1)[1]
    flip_char = "A" if token_str[-1] != "A" else "B"
    tampered_sig = token_str[:-1] + flip_char
    resp_tampered_sig = client.get(
        f"/api/telemetry/npz?token={tampered_sig}",
        environ_base={"REMOTE_ADDR": "192.168.1.100"},
    )
    assert resp_tampered_sig.status_code == 403

    flip_first = "A" if token_str[0] != "A" else "B"
    tampered_payload = flip_first + token_str[1:]
    resp_tampered_payload = client.get(
        f"/api/telemetry/npz?token={tampered_payload}",
        environ_base={"REMOTE_ADDR": "192.168.1.100"},
    )
    assert resp_tampered_payload.status_code == 403

    expired_token, _ = session_tools.create_npz_token(
        {
            "v": 1,
            "sid": "18_06_practice",
            "trk": "Willow Springs Reverse",
            "dt": "2026-11-16",
            "drv": "Alexey Guseynov",
            "ch": ["Time", "Speed"],
            "laps": None,
            "s_m": None,
            "e_m": None,
            "aux": None,
        },
        ttl_s=1800,
        now=time.time() - 3600.0,
    )
    resp_expired = client.get(
        f"/api/telemetry/npz?token={expired_token}",
        environ_base={"REMOTE_ADDR": "192.168.1.100"},
    )
    assert resp_expired.status_code == 403


def test_get_stats_and_aggregates_nan_handling_and_steering(monkeypatch: pytest.MonkeyPatch) -> None:
    """Partial NaNs should not poison min/max/aggregates; all-missing should serialize as JSON null."""
    turns_def = [{"name": "Hairpin 1", "start": 10.0, "end": 50.0, "apexes_m": [30.0]}]
    laps_fixture = [
        {
            "session_id": "s1.csv",
            "date": "2026-11-16",
            "driver_name": "Driver A",
            "lap": 1,
            "time_s": 50.0,
            "points": [
                {"dist": 0.0, "time": 0.0, "speed": 60.0, "steering": 2.0},
                {"dist": 10.0, "time": 0.5, "speed": None, "steering": -15.0},
                {"dist": 30.0, "time": 1.5, "speed": 35.0, "steering": -24.5},
                {"dist": 50.0, "time": 2.5, "speed": None, "steering": 5.0},
                {"dist": 70.0, "time": 3.5, "speed": 70.0, "steering": 0.0},
            ],
            "sector_times": [50.0],
            "turn_times": [2.0],
            "turns_def": turns_def,
        },
        {
            "session_id": "s1.csv",
            "date": "2026-11-16",
            "driver_name": "Driver A",
            "lap": 2,
            "time_s": 51.0,
            "points": [
                {"dist": 0.0, "time": 0.0, "speed": None, "steering": None},
                {"dist": 30.0, "time": 1.5, "speed": None, "steering": None},
                {"dist": 70.0, "time": 3.5, "speed": None, "steering": None},
            ],
            "sector_times": [51.0],
            "turn_times": [2.5],
            "turns_def": turns_def,
        },
    ]

    monkeypatch.setattr(lap_tools, "_load_all_telemetry_laps", lambda *args, **kwargs: laps_fixture)

    stats_json = server.get_stats(track="TestTrack", turn_index=0)

    def _reject_nonfinite(const: str) -> None:
        raise ValueError(f"Non-standard JSON constant: {const}")

    stats = json.loads(stats_json, parse_constant=_reject_nonfinite)
    assert len(stats) == 2
    assert stats[0]["turn_index"] == 0

    # Lap 1 has finite samples around NaNs: interpolated speeds and apex min/max must be finite.
    assert stats[0]["entry_speed_kmh"] == 51.7
    assert stats[0]["exit_speed_kmh"] == 52.5
    assert stats[0]["apexes"][0]["min_speed_kmh"] == 35.0
    assert stats[0]["apexes"][0]["max_steering_deg"] == 24.5

    # Lap 2 has all-missing speed & steering: must be represented as None (JSON null).
    assert stats[1]["entry_speed_kmh"] is None
    assert stats[1]["exit_speed_kmh"] is None
    assert stats[1]["apexes"][0]["min_speed_kmh"] is None
    assert stats[1]["apexes"][0]["max_steering_deg"] is None

    aggs = server.get_aggregates(track="TestTrack")
    aggs_json = json.dumps(aggs, allow_nan=False)
    aggs_parsed = json.loads(aggs_json, parse_constant=_reject_nonfinite)
    assert "Turn Hairpin 1" not in aggs_parsed
    t1 = aggs_parsed["Hairpin 1"]
    assert t1["min_speed_avg_kmh"] == 35.0
    assert t1["min_speed_std_kmh"] == 0.0
    assert t1["max_steering_avg_deg"] == 24.5
    assert t1["max_steering_std_deg"] == 0.0


def test_get_pace_summary_day_wide_matches_single_session_lap_numbers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Day-wide get_pace_summary(session_id=None) must match each CSV to its own session_id
    so _override_with_official_laps applies the right official lap numbers and times."""
    tel_dir = tmp_path / "telemetry"
    tel_dir.mkdir()

    def _make_csv(laps_spec: list[tuple[int, float]]) -> str:
        lines = [
            "Format,RaceTools CSV",
            "Driver name,Driver A",
            "",
            "Time,Latitude,Longitude,Record,Lap,Lap Distance (m),Speed",
        ]
        t_cur = 0.0
        rec = 1
        for lap_num, dur in laps_spec:
            for frac, dist in [(0.0, 0.0), (0.5, 100.0), (1.0, 200.0)]:
                ts = pd.Timestamp("2026-11-16T18:00:00Z") + pd.Timedelta(seconds=t_cur + dur * frac)
                ts_str = ts.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
                lines.append(f"{ts_str},52.275,-1.095,{rec},{lap_num},{dist},20.0")
                rec += 1
            t_cur += dur
        return "\n".join(lines) + "\n"

    (tel_dir / "17_00_practice_driver_a.csv").write_text(_make_csv([(1, 11.0), (2, 11.2), (3, 11.4)]))
    (tel_dir / "18_06_practice_driver_a.csv").write_text(_make_csv([(1, 12.0), (2, 10.0), (3, 9.5)]))

    class DummySession:
        def __init__(self, sid: str) -> None:
            self.meeting_dir = str(tmp_path)
            self.meeting_folder = "2026-11-16_willow"
            self.session_id = sid
            self.league = "kartsim"
            self.class_name = ["ka100"]
            self.date = "2026-11-16"
            self.track_name = "Willow Springs Reverse"

    sessions = [DummySession("17_00_practice"), DummySession("18_06_practice")]
    df_official = pd.DataFrame([
        {
            "SessionID": "17_00_practice", "Name": "Driver A", "Lap": 1,
            "LapTimeSeconds": 11.02, "LapTime": "11.020", "LapTimeDeleted": False,
        },
        {
            "SessionID": "17_00_practice", "Name": "Driver A", "Lap": 2,
            "LapTimeSeconds": 11.22, "LapTime": "11.220", "LapTimeDeleted": False,
        },
        {
            "SessionID": "17_00_practice", "Name": "Driver A", "Lap": 3,
            "LapTimeSeconds": 11.42, "LapTime": "11.420", "LapTimeDeleted": False,
        },
        {
            "SessionID": "18_06_practice", "Name": "Driver A", "Lap": 2,
            "LapTimeSeconds": 12.01, "LapTime": "12.010", "LapTimeDeleted": False,
        },
        {
            "SessionID": "18_06_practice", "Name": "Driver A", "Lap": 3,
            "LapTimeSeconds": 10.01, "LapTime": "10.010", "LapTimeDeleted": False,
        },
        {
            "SessionID": "18_06_practice", "Name": "Driver A", "Lap": 4,
            "LapTimeSeconds": 9.51, "LapTime": "9.510", "LapTimeDeleted": False,
        },
    ])
    mock_track = {
        "lap_length": 200.0,
        "sector_end": [100.0, 200.0],
        "turns": [
            {"name": "Turn 1", "start": 0.0, "apex": [50.0], "end": 100.0},
            {"name": "Turn 2", "start": 100.0, "apex": [150.0], "end": 200.0},
        ],
    }

    def _find_sessions(self: object, **kwargs: object) -> list[DummySession]:
        sid = kwargs.get("session_id")
        if sid:
            return [s for s in sessions if s.session_id == sid]
        return list(sessions)

    monkeypatch.setattr("race_db.RaceDB.find_sessions", _find_sessions)
    monkeypatch.setattr("race_db.RaceDB.get_track", lambda self, track: mock_track)
    monkeypatch.setattr("race_db.RaceDB.get_session_drivers", lambda self, sid, mf=None: ["Driver A"])
    monkeypatch.setattr("race_db.RaceDB.load", lambda self, **kwargs: df_official)
    monkeypatch.setattr(lap_tools, "is_lap_valid", lambda dists, turns, length: True)

    single = server.get_pace_summary(
        track="Willow Springs Reverse",
        date="2026-11-16",
        session_id="18_06_practice",
        driver_name="Driver A",
    )
    day_wide = server.get_pace_summary(
        track="Willow Springs Reverse",
        date="2026-11-16",
        session_id=None,
        driver_name="Driver A",
    )

    assert set(single.keys()) == {"fastest_driver", "drivers", "comparisons"}
    assert set(day_wide.keys()) == {"fastest_driver", "drivers", "comparisons"}
    assert single["fastest_driver"] == "Driver A"
    assert day_wide["fastest_driver"] == "Driver A"
    assert single["comparisons"] == {}
    assert day_wide["comparisons"] == {}

    single_drv = single["drivers"]["Driver A"]
    day_drv = day_wide["drivers"]["Driver A"]
    assert single_drv["actual_best_lap"] == 4
    assert single_drv["actual_best_s"] == pytest.approx(9.51, abs=0.001)
    assert day_drv["actual_best_lap"] == single_drv["actual_best_lap"]
    assert day_drv["actual_best_s"] == pytest.approx(single_drv["actual_best_s"], abs=0.001)
    assert day_drv["actual_best_session"] == "18_06_practice"
    assert day_drv["session_id"] == "18_06_practice"
    assert [t["turn_index"] for t in day_drv["turns"]] == [0, 1]
    assert [t["best_lap"] for t in day_drv["turns"]] == [4, 4]
    assert [t["best_session"] for t in day_drv["turns"]] == ["18_06_practice", "18_06_practice"]


def test_get_stats_canonical_session_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Bug #7: get_stats returns canonical session_id without .csv or driver suffix."""
    tel_dir = tmp_path / "telemetry"
    tel_dir.mkdir()
    csv_file = tel_dir / "18_06_practice_alexey_guseynov.csv"
    csv_file.write_text(
        "Driver name,Alexey Guseynov\n"
        "\n"
        "Time,Latitude,Longitude,Record,Lap,Lap Distance (m),Speed,Steering Angle\n"
        "2026-11-16T18:00:00.000Z,52.275,-1.095,1,1,0.0,15.0,0.0\n"
        "2026-11-16T18:00:02.000Z,52.275,-1.095,2,1,50.0,15.0,0.0\n"
        "2026-11-16T18:00:02.000Z,52.275,-1.095,3,2,0.0,15.0,0.0\n"
        "2026-11-16T18:00:03.000Z,52.275,-1.095,4,2,15.0,15.0,5.0\n"
        "2026-11-16T18:00:04.000Z,52.275,-1.095,5,2,30.0,10.0,-15.0\n"
        "2026-11-16T18:00:05.000Z,52.275,-1.095,6,2,50.0,18.0,2.0\n",
        encoding="utf-8",
    )

    class _MockSession:
        def __init__(self) -> None:
            self.session_id = "18_06_practice"
            self.meeting_dir = str(tmp_path)
            self.meeting_folder = "2026-11-16_willow"
            self.date = "2026-11-16"
            self.league = "kartsim"
            self.class_name = ["ka100"]

    mock_track = {
        "lap_length": 50.0,
        "sector_end": [50.0],
        "turns": [
            {"name": "Hairpin 1", "start": 10.0, "end": 25.0, "apex": [18.0]},
            {"name": "Hairpin 2", "start": 30.0, "end": 45.0, "apex": [38.0]},
        ],
    }

    monkeypatch.setattr("race_db.RaceDB.find_sessions", lambda self, **kwargs: [_MockSession()])
    monkeypatch.setattr("race_db.RaceDB.get_track", lambda self, track: mock_track)
    monkeypatch.setattr("race_db.RaceDB.get_session_drivers", lambda self, sid, mf=None: ["Alexey Guseynov"])
    monkeypatch.setattr("race_db.RaceDB.load", lambda self, **kwargs: pd.DataFrame())
    monkeypatch.setattr(lap_tools, "is_lap_valid", lambda dists, turns, length: True)

    whole = json.loads(server.get_stats(track="Willow Springs Reverse", date="2026-11-16", session_id="18_06_practice"))
    assert len(whole) >= 1
    assert whole[0]["session_id"] == "18_06_practice"

    per_turn = json.loads(
        server.get_stats(track="Willow Springs Reverse", date="2026-11-16", session_id="18_06_practice", turn_index=0)
    )
    assert len(per_turn) >= 1
    assert per_turn[0]["session_id"] == "18_06_practice"
    assert per_turn[0]["turn_index"] == 0
    assert per_turn[0]["turn_name"] == "Hairpin 1"


def test_pace_summary_and_aggregates_preserve_canonical_turn_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T11: get_pace_summary, get_aggregates, and get_stats preserve turns[i].name verbatim
    without prepending 'Turn ' to named corners, falling back to 'Turn {i+1}' only when unnamed."""
    turns_def = [
        {"name": "Turn 1", "start": 10.0, "end": 40.0, "apex": [25.0]},
        {"name": "Priory", "start": 50.0, "end": 90.0, "apex": [70.0]},
        {"name": "1", "start": 100.0, "end": 140.0, "apex": [120.0]},
        {"name": "", "start": 150.0, "end": 190.0, "apex": [170.0]},
    ]
    laps_fixture = [
        {
            "session_id": "12_34_qualifying",
            "lap_id_stem": "12_34_qualifying_driver_a",
            "date": "2026-11-21",
            "driver_name": "Driver A",
            "lap": 1,
            "time_s": 40.0,
            "points": [
                {"dist": 0.0, "time": 0.0, "speed": 60.0, "steering": 0.0},
                {"dist": 25.0, "time": 1.5, "speed": 45.0, "steering": 10.0},
                {"dist": 70.0, "time": 4.0, "speed": 42.0, "steering": -15.0},
                {"dist": 120.0, "time": 7.0, "speed": 50.0, "steering": 12.0},
                {"dist": 170.0, "time": 10.0, "speed": 48.0, "steering": -10.0},
                {"dist": 200.0, "time": 12.0, "speed": 65.0, "steering": 0.0},
            ],
            "sector_times": [40.0],
            "turn_times": [2.5, 3.0, 2.8, 3.1],
            "turns_def": turns_def,
        }
    ]
    monkeypatch.setattr(lap_tools, "_load_all_telemetry_laps", lambda *args, **kwargs: laps_fixture)

    pace = server.get_pace_summary(track="Silverstone", date="2026-11-21")
    assert set(pace.keys()) == {"fastest_driver", "drivers", "comparisons"}
    pace_drv = pace["drivers"]["Driver A"]
    assert [t["turn_index"] for t in pace_drv["turns"]] == [0, 1, 2, 3]
    assert [t["name"] for t in pace_drv["turns"]] == ["Turn 1", "Priory", "1", "Turn 4"]
    assert "Turn Priory" not in [t["name"] for t in pace_drv["turns"]]

    aggs = server.get_aggregates(track="Silverstone", date="2026-11-21")
    for expected_key in ("Turn 1", "Priory", "1", "Turn 4"):
        assert expected_key in aggs
    assert "Turn Priory" not in aggs

    priory_stats = json.loads(server.get_stats(track="Silverstone", date="2026-11-21", turn_index=1))
    assert priory_stats[0]["turn_index"] == 1
    assert priory_stats[0]["turn_name"] == "Priory"

    unnamed_stats = json.loads(server.get_stats(track="Silverstone", date="2026-11-21", turn_index=3))
    assert unnamed_stats[0]["turn_index"] == 3
    assert unnamed_stats[0]["turn_name"] == "Turn 4"


def test_get_pace_summary_multi_driver_separate_sessions_no_root_hoisting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Day-wide multi-driver query across separate single-driver sessions must return uniform
    {fastest_driver, drivers, comparisons} with each driver's name matching its own session."""
    tel_dir = tmp_path / "telemetry"
    tel_dir.mkdir()

    def _make_csv(driver: str, laps_spec: list[tuple[int, float]]) -> str:
        lines = [
            "Format,RaceTools CSV",
            f"Driver name,{driver}",
            "",
            "Time,Latitude,Longitude,Record,Lap,Lap Distance (m),Speed",
        ]
        t_cur = 0.0
        rec = 1
        for lap_num, dur in laps_spec:
            for frac, dist in [(0.0, 0.0), (0.5, 100.0), (1.0, 200.0)]:
                ts = pd.Timestamp("2026-11-25T16:00:00Z") + pd.Timedelta(seconds=t_cur + dur * frac)
                ts_str = ts.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
                lines.append(f"{ts_str},52.275,-1.095,{rec},{lap_num},{dist},22.0")
                rec += 1
            t_cur += dur
        return "\n".join(lines) + "\n"

    (tel_dir / "16_00_practice_katia_guseinova.csv").write_text(
        _make_csv("Katia Guseinova", [(1, 10.2), (2, 9.5)])
    )
    (tel_dir / "17_00_practice_alexey_guseynov.csv").write_text(
        _make_csv("Alexey Guseynov", [(1, 11.4), (2, 10.8)])
    )

    class DummySession:
        def __init__(self, sid: str) -> None:
            self.meeting_dir = str(tmp_path)
            self.meeting_folder = "2026-11-25_willow"
            self.session_id = sid
            self.league = "kartsim"
            self.class_name = ["ka100"]
            self.date = "2026-11-25"
            self.track_name = "Willow Springs Reverse"

    sessions = [DummySession("16_00_practice"), DummySession("17_00_practice")]
    mock_track = {
        "lap_length": 200.0,
        "sector_end": [100.0, 200.0],
        "turns": [
            {"name": "Turn 1", "start": 0.0, "apex": [50.0], "end": 100.0},
            {"name": "Turn 2", "start": 100.0, "apex": [150.0], "end": 200.0},
        ],
    }

    monkeypatch.setattr("race_db.RaceDB.find_sessions", lambda self, **kwargs: list(sessions))
    monkeypatch.setattr("race_db.RaceDB.get_track", lambda self, track: mock_track)
    monkeypatch.setattr(
        "race_db.RaceDB.get_session_drivers",
        lambda self, sid, mf=None: ["Katia Guseinova"] if sid == "16_00_practice" else ["Alexey Guseynov"]
    )
    monkeypatch.setattr("race_db.RaceDB.load", lambda self, **kwargs: pd.DataFrame())
    monkeypatch.setattr(lap_tools, "is_lap_valid", lambda dists, turns, length: True)

    res = server.get_pace_summary(track="Willow Springs Reverse", date="2026-11-25")
    assert set(res.keys()) == {"fastest_driver", "drivers", "comparisons"}
    assert "driver_name" not in res
    assert res["fastest_driver"] == "Katia Guseinova"
    assert list(res["drivers"].keys()) == ["Katia Guseinova", "Alexey Guseynov"]
    assert res["drivers"]["Katia Guseinova"]["driver_name"] == "Katia Guseinova"
    assert res["drivers"]["Katia Guseinova"]["actual_best_session"] == "16_00_practice"
    assert [t["best_session"] for t in res["drivers"]["Katia Guseinova"]["turns"]] == [
        "16_00_practice",
        "16_00_practice",
    ]
    assert res["drivers"]["Alexey Guseynov"]["driver_name"] == "Alexey Guseynov"
    assert res["drivers"]["Alexey Guseynov"]["actual_best_session"] == "17_00_practice"
    assert list(res["comparisons"].keys()) == ["Alexey Guseynov"]
    assert res["comparisons"]["Alexey Guseynov"]["reference_driver_name"] == "Katia Guseinova"
