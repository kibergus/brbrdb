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

"""Integration parity tests for the Python and Node.js Telemetry Viewer Companion sidecars."""

from __future__ import annotations

from collections.abc import Callable, Iterator
import base64
import contextlib
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.request

import pytest

SIDECAR_DIR = (
    Path(__file__).resolve().parent.parent
    / '.agents'
    / 'plugins'
    / 'brbrtelemetry'
    / 'sidecars'
    / 'telemetry-viewer'
)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return int(s.getsockname()[1])


def _http_request(
    url: str,
    method: str = 'GET',
    body: Any | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req_headers: dict[str, str] = dict(headers or {})
    data_bytes: bytes | None = None
    if body is not None:
        data_bytes = json.dumps(body).encode('utf-8')
        req_headers.setdefault('Content-Type', 'application/json')
    req = urllib.request.Request(url, data=data_bytes, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), resp_headers, resp.read()
    except urllib.error.HTTPError as exc:
        err_headers = {k.lower(): v for k, v in exc.headers.items()}
        return int(exc.code), err_headers, exc.read()


def _mcp_rpc(base_url: str, payload: Any) -> tuple[int, Any]:
    status, _, raw = _http_request(f'{base_url}/mcp', method='POST', body=payload)
    parsed = json.loads(raw.decode('utf-8')) if raw else None
    return status, parsed


def _mcp_tool_call(base_url: str, req_id: int, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    status, rpc_res = _mcp_rpc(
        base_url,
        {
            'jsonrpc': '2.0',
            'id': req_id,
            'method': 'tools/call',
            'params': {'name': tool_name, 'arguments': arguments},
        },
    )
    assert status == 200
    assert rpc_res['result'].get('isError') is not True, rpc_res
    parsed: dict[str, Any] = json.loads(rpc_res['result']['content'][0]['text'])
    return parsed


class _SimpleWsClient:
    """Minimal stdlib RFC 6455 client for testing sidecar WebSocket broadcasts."""

    def __init__(self, port: int, path: str = '/ws') -> None:
        self._sock = socket.create_connection(('127.0.0.1', port), timeout=5.0)
        key = base64.b64encode(os.urandom(16)).decode('ascii')
        handshake = (
            f'GET {path} HTTP/1.1\r\n'
            f'Host: 127.0.0.1:{port}\r\n'
            'Upgrade: websocket\r\n'
            'Connection: Upgrade\r\n'
            f'Sec-WebSocket-Key: {key}\r\n'
            'Sec-WebSocket-Version: 13\r\n\r\n'
        )
        self._sock.sendall(handshake.encode('ascii'))
        buf = b''
        while b'\r\n\r\n' not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise RuntimeError('WebSocket handshake closed prematurely')
            buf += chunk
        header_part, remainder = buf.split(b'\r\n\r\n', 1)
        if b'101' not in header_part.splitlines()[0]:
            raise RuntimeError(f'Unexpected WS status: {header_part!r}')
        self._buf = remainder

    def __enter__(self) -> _SimpleWsClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise RuntimeError('Socket closed while reading WS frame')
            self._buf += chunk
        out = self._buf[:n]
        self._buf = self._buf[n:]
        return out

    def recv_json(self, timeout: float = 4.0) -> dict[str, Any]:
        self._sock.settimeout(timeout)
        while True:
            hdr = self._read_exact(2)
            opcode = hdr[0] & 0x0F
            length = hdr[1] & 0x7F
            if length == 126:
                length = struct.unpack('>H', self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack('>Q', self._read_exact(8))[0]
            payload = self._read_exact(length)
            if opcode == 0x1:
                parsed: dict[str, Any] = json.loads(payload.decode('utf-8'))
                return parsed

    def recv_until(
        self,
        predicate: Callable[[dict[str, Any]], bool],
        timeout: float = 4.0,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            remaining = max(0.05, deadline - time.monotonic())
            msg = self.recv_json(timeout=remaining)
            if predicate(msg):
                return msg
            if time.monotonic() >= deadline:
                raise TimeoutError('Timed out waiting for matching WS frame')

    def ping_pong(self, payload: bytes, timeout: float = 4.0) -> bytes:
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        frame = bytes([0x89, 0x80 | len(payload)]) + mask + masked
        self._sock.sendall(frame)
        self._sock.settimeout(timeout)
        while True:
            hdr = self._read_exact(2)
            opcode = hdr[0] & 0x0F
            length = hdr[1] & 0x7F
            if length == 126:
                length = struct.unpack('>H', self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack('>Q', self._read_exact(8))[0]
            body = self._read_exact(length)
            if opcode == 0xA:
                return body

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


@contextlib.contextmanager
def _run_sidecar(
    runtime: str,
    tmp_path: Path,
    *,
    bind_workspace: bool = True,
    cwd: Path | None = None,
) -> Iterator[tuple[int, Path]]:
    if runtime == 'node' and shutil.which('node') is None:
        pytest.skip('Node.js not installed')

    port = _find_free_port()
    env = os.environ.copy()
    env['ANTIGRAVITY_SIDECAR_WEB_PORT'] = str(port)
    env['BRBR_COMPANION_WS_PORT'] = str(port)
    env['BRBR_COMPANION_STATE_FILE'] = str(tmp_path / f'{runtime}_state.json')
    env['BRBR_COMPANION_LOG_FILE'] = str(tmp_path / f'{runtime}_companion.log')

    if bind_workspace:
        workspace_dir = tmp_path / 'workspace'
        (workspace_dir / 'studies').mkdir(parents=True, exist_ok=True)
        env['BRBR_WORKSPACE_DIR'] = str(workspace_dir)
        env['BRBR_STUDIES_DIR'] = str(workspace_dir / 'studies')
    else:
        workspace_dir = cwd or tmp_path
        env.pop('BRBR_WORKSPACE_DIR', None)
        env.pop('BRBR_STUDIES_DIR', None)

    cmd = (
        [sys.executable, str(SIDECAR_DIR / 'server.py')]
        if runtime == 'python'
        else ['node', str(SIDECAR_DIR / 'server.mjs')]
    )
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    deadline = time.monotonic() + 8.0
    healthy = False
    while time.monotonic() < deadline:
        try:
            status, _, raw = _http_request(f'http://127.0.0.1:{port}/health')
            if status == 200 and json.loads(raw.decode('utf-8')).get('ok') is True:
                healthy = True
                break
        except Exception:
            time.sleep(0.05)

    if not healthy:
        proc.terminate()
        out, err = proc.communicate(timeout=3)
        raise RuntimeError(f'Sidecar ({runtime}) failed to start: {out!r} {err!r}')

    try:
        yield port, workspace_dir
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture(params=['python', 'node'])
def sidecar_instance(
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> Iterator[tuple[str, int, Path]]:
    runtime = str(request.param)
    with _run_sidecar(runtime, tmp_path) as (port, workspace_dir):
        yield runtime, port, workspace_dir


def test_sidecar_studies_manifest_cors_and_path_jailing(
    sidecar_instance: tuple[str, int, Path],
    tmp_path: Path,
) -> None:
    _, port, workspace_dir = sidecar_instance
    base_url = f'http://127.0.0.1:{port}'
    studies_dir = workspace_dir / 'studies'

    # Populate two studies (vector + session-filtered channel in A; heatmap + cursor JSON in B)
    study_a = studies_dir / '2026-04-12_buckmore_braking'
    (study_a / 'overlays').mkdir(parents=True)
    (study_a / 'channels').mkdir(parents=True)
    (study_a / 'overlays' / 'brake_markers.geojson').write_text(
        json.dumps({
            'type': 'FeatureCollection',
            'metadata': {'id': 'brake_markers', 'label': 'Braking Markers', 'render': 'vector'},
            'features': [],
        }),
        encoding='utf-8',
    )
    (study_a / 'channels' / 'trail_brake.json').write_text(
        json.dumps({
            'schema': 'brbr.custom_channel.v1',
            'channel_id': 'trail_brake',
            'label': 'Trail Brake',
            'unit': '%',
            'group': 'braking',
            'match': {'date': '2026-04-12', 'track': 'Buckmore Park', 'session_id': 's1'},
            'series': [],
        }),
        encoding='utf-8',
    )

    study_b = studies_dir / '2026-04-12_buckmore_eeg'
    (study_b / 'overlays').mkdir(parents=True)
    (study_b / 'overlays' / 'theta_heat.geojson').write_text(
        json.dumps({
            'type': 'FeatureCollection',
            'metadata': {'id': 'theta_heat', 'label': 'Theta Heatmap', 'render': 'heatmap'},
            'features': [],
        }),
        encoding='utf-8',
    )
    (study_b / 'overlays' / 'gaze_custom.json').write_text(
        json.dumps({
            'schema': 'brbr.cursor_overlay.v1',
            'id': 'gaze_custom',
            'label': 'Custom Cursor Gaze',
            'render': 'cursor',
            'primitives': [
                {'type': 'kart_marker', 'radius_px': 5},
                {'type': 'ray', 'heading_channel': 'Gaze Heading', 'length_m': 60},
            ],
        }),
        encoding='utf-8',
    )
    (study_b / 'plot_groups.json').write_text(
        json.dumps({'groups': [{'id': 'valid_grp', 'channels': [None, 'ch1']}]}),
        encoding='utf-8',
    )

    # Secret file (and dangling target) outside studies/ with symlinks inside study_a
    outside_secret = tmp_path / 'outside_secret.geojson'
    outside_secret.write_text('{"secret": true}', encoding='utf-8')
    (study_a / 'overlays' / 'escape.geojson').symlink_to(outside_secret)
    (study_a / 'overlays' / 'dangling_escape.geojson').symlink_to(tmp_path / 'does_not_exist.geojson')

    # 1. Preflight CORS + Private Network Access headers
    opt_status, opt_headers, _ = _http_request(
        f'{base_url}/api/workspace/manifest',
        method='OPTIONS',
        headers={'Access-Control-Request-Private-Network': 'true'},
    )
    assert opt_status == 204
    assert opt_headers.get('access-control-allow-origin') == '*'
    assert opt_headers.get('access-control-allow-private-network') == 'true'

    # 2. Study discovery
    st_status, st_headers, st_raw = _http_request(f'{base_url}/api/workspace/studies')
    assert st_status == 200
    assert st_headers.get('access-control-allow-private-network') == 'true'
    study_ids = {s['id'] for s in json.loads(st_raw.decode('utf-8'))['studies']}
    assert {'2026-04-12_buckmore_braking', '2026-04-12_buckmore_eeg'}.issubset(study_ids)

    # 3. Scoped manifest, cross-study refs, symlink exclusion, and channel match filtering
    man_url = (
        f'{base_url}/api/workspace/manifest'
        '?study=2026-04-12_buckmore_braking'
        '&overlays=brake_markers,2026-04-12_buckmore_eeg/overlays/theta_heat,2026-04-12_buckmore_eeg/gaze_custom'
        '&date=2026-04-12&track=Buckmore%20Park&session_id=s1'
    )
    m_status, _, m_raw = _http_request(man_url)
    assert m_status == 200
    manifest = json.loads(m_raw.decode('utf-8'))
    assert manifest['study'] == '2026-04-12_buckmore_braking'
    ov_by_id = {o['id']: o for o in manifest['overlays']}
    assert {'brake_markers', '2026-04-12_buckmore_eeg/overlays/theta_heat'}.issubset(ov_by_id)
    assert ov_by_id['2026-04-12_buckmore_eeg/gaze_custom']['render'] == 'cursor'
    assert 'escape' not in ov_by_id
    assert [c['channel_id'] for c in manifest['channels']] == ['trail_brake']
    assert [g['id'] for g in manifest['plot_groups']] == ['braking']
    assert manifest['plot_layout'] is None

    # Mismatched date filters custom channel; study_b discovers cursor overlay without plot_groups
    _, _, miss_raw = _http_request(
        f'{base_url}/api/workspace/manifest?study=2026-04-12_buckmore_braking&date=2099-01-01'
    )
    assert json.loads(miss_raw.decode('utf-8'))['channels'] == []

    _, _, sb_raw = _http_request(f'{base_url}/api/workspace/manifest?study=2026-04-12_buckmore_eeg')
    sb_manifest = json.loads(sb_raw.decode('utf-8'))
    sb_overlays = {o['id']: o for o in sb_manifest['overlays']}
    assert [g['id'] for g in sb_manifest['plot_groups']] == ['valid_grp']
    assert 'plot_groups' not in sb_overlays
    assert sb_overlays['gaze_custom']['render'] == 'cursor'
    assert sb_overlays['gaze_custom']['label'] == 'Custom Cursor Gaze'
    assert sb_overlays['gaze_custom']['path'] == '2026-04-12_buckmore_eeg/overlays/gaze_custom.json'

    # 4. Path jailing & HTTP methods on /files/<subpath>
    file_url = f'{base_url}/files/2026-04-12_buckmore_braking/overlays/brake_markers.geojson'
    ok_status, _, ok_bytes = _http_request(file_url)
    assert ok_status == 200
    assert json.loads(ok_bytes.decode('utf-8'))['metadata']['id'] == 'brake_markers'

    head_status, head_hdrs, head_bytes = _http_request(file_url, method='HEAD')
    assert head_status == 200 and head_bytes == b''
    assert 'application/geo+json' in head_hdrs.get('content-type', '')

    assert _http_request(file_url, method='POST', body={})[0] == 405
    assert _http_request(f'{base_url}/files/2026-04-12_buckmore_braking/overlays/missing.geojson')[0] == 404
    assert _http_request(f'{base_url}/files/%ZZ/bad.geojson')[0] == 400
    assert _http_request(f'{base_url}/files/%2e%2e/outside_secret.geojson')[0] == 403
    assert _http_request(f'{base_url}/files/2026-04-12_buckmore_braking/overlays/escape.geojson')[0] == 403
    assert _http_request(f'{base_url}/files/2026-04-12_buckmore_braking/overlays/dangling_escape.geojson')[0] == 403

    # 5. /api/workspace, GET /api/action, non-object JSON guards, and default wrapper HTML
    assert _http_request(f'{base_url}/api/workspace', method='POST', body=[])[0] == 400
    assert _http_request(f'{base_url}/api/action', method='POST', body=[])[0] == 400
    ws_post_st, _, ws_post_raw = _http_request(
        f'{base_url}/api/workspace',
        method='POST',
        body={'study': '2026-04-12_buckmore_eeg', 'overlays': ['theta_heat']},
    )
    assert ws_post_st == 200
    assert json.loads(ws_post_raw.decode('utf-8'))['active_study'] == '2026-04-12_buckmore_eeg'

    ws_null_st, _, ws_null_raw = _http_request(
        f'{base_url}/api/workspace',
        method='POST',
        body={'study': None},
    )
    assert ws_null_st == 200
    assert json.loads(ws_null_raw.decode('utf-8'))['active_study'] == '2026-04-12_buckmore_eeg'

    ws_get_st, _, ws_get_raw = _http_request(f'{base_url}/api/workspace')
    assert ws_get_st == 200
    ws_get = json.loads(ws_get_raw.decode('utf-8'))
    assert ws_get['active_study'] == '2026-04-12_buckmore_eeg'
    assert ws_get['active_overlays'] == ['theta_heat']

    act_get_st, _, act_get_raw = _http_request(f'{base_url}/api/action')
    assert act_get_st == 200
    assert json.loads(act_get_raw.decode('utf-8'))['activeStudy'] == '2026-04-12_buckmore_eeg'

    wrap_st, wrap_hdrs, wrap_raw = _http_request(f'{base_url}/?url=/telemetry/kartsim/cadet/2026-04-12/Buckmore')
    assert wrap_st == 200
    assert 'text/html' in wrap_hdrs.get('content-type', '')
    assert '<iframe id="viewer"' in wrap_raw.decode('utf-8')


def test_sidecar_mcp_tools_and_websocket_live_sync(
    sidecar_instance: tuple[str, int, Path],
    tmp_path: Path,
) -> None:
    _, port, workspace_dir = sidecar_instance
    base_url = f'http://127.0.0.1:{port}'
    studies_dir = workspace_dir / 'studies'

    with _SimpleWsClient(port) as ws:
        assert ws.recv_json(timeout=4.0)['type'] == 'COMPANION_READY'
        assert ws.ping_pong(b'hi') == b'hi'

        # 1. MCP JSON-RPC protocol checks (initialize, tools/list, notifications, errors, batch)
        _, init_res = _mcp_rpc(base_url, {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}})
        assert init_res['result']['serverInfo']['name'] == 'brbrtelemetry-companion'

        _, list_res = _mcp_rpc(base_url, {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}})
        tool_names = {t['name'] for t in list_res['result']['tools']}
        assert tool_names == {
            'set_telemetry_view',
            'list_workspace_studies',
            'register_plot_group',
            'sync_workspace_data',
            'get_telemetry_view_status',
        }

        notif_status, _ = _mcp_rpc(base_url, {'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        assert notif_status == 202

        _, bad_method = _mcp_rpc(base_url, {'jsonrpc': '2.0', 'id': 21, 'method': 'no/suchMethod', 'params': {}})
        assert bad_method['error']['code'] == -32601

        _, unknown_tool = _mcp_rpc(
            base_url,
            {'jsonrpc': '2.0', 'id': 22, 'method': 'tools/call', 'params': {'name': 'missing_tool', 'arguments': {}}},
        )
        assert unknown_tool['result']['isError'] is True

        batch_status, batch_res = _mcp_rpc(
            base_url,
            [
                {'jsonrpc': '2.0', 'id': 23, 'method': 'ping', 'params': {}},
                {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            ],
        )
        assert batch_status == 200 and len(batch_res) == 1 and batch_res[0]['id'] == 23

        # 2. register_plot_group writes plot_groups.json and preserves existing layout & folder metadata
        _mcp_tool_call(
            base_url,
            3,
            'register_plot_group',
            {
                'study': '2026-04-12_eeg',
                'id': 'eeg',
                'label': 'EEG',
                'folder': 'neuro',
                'folder_label': 'EEG & Load',
                'layout': [
                    'pedals',
                    {'folder': 'neuro', 'label': 'EEG & Load', 'items': ['eeg', 'cognition']},
                    {'folder': 'more', 'label': '•••', 'overflow': True, 'items': ['gforce', '*']},
                ],
                'y_label': 'Band Power (uV^2)',
                'channels': [
                    {'channel_id': 'eeg_alpha', 'label': 'Alpha', 'color': '#a855f7'},
                    {'channel_id': 'eeg_theta', 'label': 'Theta', 'color': '#06b6d4'},
                ],
                'open_plot': True,
            },
        )
        assert (studies_dir / '2026-04-12_eeg' / 'plot_groups.json').is_file()

        received_types = {ws.recv_json(timeout=4.0).get('type') for _ in range(2)}
        assert {'workspace_sync', 'telemetry_jump'}.issubset(received_types)

        _mcp_tool_call(
            base_url,
            31,
            'register_plot_group',
            {
                'study': '2026-04-12_eeg',
                'id': 'cognition',
                'label': 'Cognition',
                'folder': 'neuro',
                'folder_label': 'EEG & Load',
                'channels': [{'channel_id': 'cog_load', 'label': 'Load'}],
            },
        )
        assert ws.recv_json(timeout=4.0)['type'] == 'workspace_sync'

        listed = _mcp_tool_call(base_url, 32, 'list_workspace_studies', {})
        assert any(s['id'] == '2026-04-12_eeg' for s in listed['studies'])
        synced = _mcp_tool_call(base_url, 33, 'sync_workspace_data', {'study': '2026-04-12_eeg'})
        assert set(synced['plot_groups']) >= {'eeg', 'cognition'}
        assert ws.recv_json(timeout=4.0)['type'] == 'workspace_sync'

        _, _, eeg_man_raw = _http_request(f'{base_url}/api/workspace/manifest?study=2026-04-12_eeg')
        eeg_man = json.loads(eeg_man_raw.decode('utf-8'))
        assert isinstance(eeg_man['plot_layout'], list)
        assert eeg_man['plot_layout'][0] == 'pedals'
        assert eeg_man['plot_layout'][1]['folder'] == 'neuro'
        pg_by_id = {g['id']: g for g in eeg_man['plot_groups']}
        assert pg_by_id['eeg']['folder'] == 'neuro'
        assert pg_by_id['eeg']['folder_label'] == 'EEG & Load'
        assert pg_by_id['cognition']['folder'] == 'neuro'

        # 3. set_telemetry_view & /api/action broadcast 0-indexed turns without injecting turnNumber
        _mcp_tool_call(
            base_url,
            4,
            'set_telemetry_view',
            {
                'turn': 2,
                'dist': 316.5,
                'plots': ['speed', 'eeg'],
                'study': '2026-04-12_eeg',
                'overlays': ['theta_heat'],
                'trajectory_color': 'delta_t',
            },
        )
        jump_frame = ws.recv_until(lambda f: f.get('type') != 'workspace_sync')
        assert jump_frame['turn'] == 2
        assert 'turnNumber' not in jump_frame
        assert jump_frame['dist'] == 316.5
        assert jump_frame['study'] == '2026-04-12_eeg'
        assert jump_frame['overlays'] == ['theta_heat']
        assert jump_frame['tcol'] == 'delta_t'

        act_status, _, act_raw = _http_request(
            f'{base_url}/api/action',
            method='POST',
            body={'turn': 0, 'dist': 12.5},
        )
        assert act_status == 200 and json.loads(act_raw.decode('utf-8'))['ok'] is True
        zero_turn_frame = ws.recv_until(lambda f: f.get('type') != 'workspace_sync')
        assert zero_turn_frame['turn'] == 0 and 'turnNumber' not in zero_turn_frame

        # 4. Writing a new overlay triggers automatic 1s watcher workspace_sync broadcast
        ov_dir = studies_dir / '2026-04-12_eeg' / 'overlays'
        ov_dir.mkdir(parents=True, exist_ok=True)
        (ov_dir / 'theta_heat.geojson').write_text(
            '{"type": "FeatureCollection", "features": []}',
            encoding='utf-8',
        )
        assert ws.recv_json(timeout=4.0)['type'] == 'workspace_sync'

        # 5. get_telemetry_view_status & symlinked plot_groups.json overwrite protection
        status_data = _mcp_tool_call(base_url, 5, 'get_telemetry_view_status', {})
        assert status_data['clients_connected'] >= 1
        assert status_data['active_study'] == '2026-04-12_eeg'

        outside_pg = tmp_path / 'outside_pg.json'
        outside_pg.write_text('{"untouched": true}', encoding='utf-8')
        sym_study = studies_dir / '2026-04-12_sym_escape'
        sym_study.mkdir(parents=True)
        (sym_study / 'plot_groups.json').symlink_to(outside_pg)
        _, sym_err = _mcp_rpc(
            base_url,
            {
                'jsonrpc': '2.0',
                'id': 51,
                'method': 'tools/call',
                'params': {
                    'name': 'register_plot_group',
                    'arguments': {'study': '2026-04-12_sym_escape', 'id': 'pwn', 'label': 'Pwn', 'channels': []},
                },
            },
        )
        assert sym_err['result']['isError'] is True
        assert outside_pg.read_text(encoding='utf-8') == '{"untouched": true}'

    # 6. Outer wrapper socket (/ws?role=wrapper) preserves URL fragment order in navigation
    with _SimpleWsClient(port, path='/ws?role=wrapper') as wrapper_ws:
        assert wrapper_ws.recv_json(timeout=4.0)['type'] == 'COMPANION_READY'
        _, _, st_raw2 = _http_request(f'{base_url}/health')
        assert json.loads(st_raw2.decode('utf-8'))['clientsConnected'] == 0

        _mcp_tool_call(
            base_url,
            6,
            'set_telemetry_view',
            {'session_url': 'https://brbrdb.brbrkitten.com/telemetry/kartsim/senior/2026-04-12/buckmore#turn-4'},
        )
        nav_frame = wrapper_ws.recv_json(timeout=4.0)
        assert nav_frame['type'] == 'wrapper_navigate'
        assert nav_frame['sessionUrl'].startswith('/telemetry/kartsim/senior/2026-04-12/buckmore')
        assert nav_frame['sessionUrl'].endswith('#turn-4')
        assert 'companion=1' in nav_frame['sessionUrl'].split('#', 1)[0]
        assert 'https://brbrdb.brbrkitten.com/auth?' in nav_frame['authTarget']
        assert 'next=%2Ftelemetry%2Fkartsim%2Fsenior%2F2026-04-12%2Fbuckmore' in nav_frame['authTarget']


@pytest.mark.parametrize('server_runtime', ['python', 'node'])
@pytest.mark.parametrize('bridge_runtime', ['python', 'node'])
def test_mcp_stdio_bridge_forwards_workspace_cwd(
    server_runtime: str,
    bridge_runtime: str,
    tmp_path: Path,
) -> None:
    if bridge_runtime == 'node' and shutil.which('node') is None:
        pytest.skip('Node.js not installed')

    adopted_workspace = tmp_path / 'agent_cwd_workspace'
    adopted_workspace.mkdir(parents=True)
    # Start server from a simulated ~/.gemini/plugins/... path so default workspace isn't bound
    fake_global_dir = tmp_path / '.gemini' / 'plugins' / 'brbrtelemetry'
    fake_global_dir.mkdir(parents=True)

    with _run_sidecar(server_runtime, tmp_path, bind_workspace=False, cwd=fake_global_dir) as (port, _):
        bridge_env = os.environ.copy()
        bridge_env['ANTIGRAVITY_SIDECAR_WEB_PORT'] = str(port)
        bridge_env['BRBR_COMPANION_WS_PORT'] = str(port)

        cmd = (
            [sys.executable, str(SIDECAR_DIR / 'mcp_stdio.py')]
            if bridge_runtime == 'python'
            else ['node', str(SIDECAR_DIR / 'mcp_stdio.mjs')]
        )
        stdin_lines = '\n'.join([
            json.dumps({'jsonrpc': '2.0', 'id': 10, 'method': 'initialize', 'params': {}}),
            json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}),
            json.dumps({
                'jsonrpc': '2.0',
                'id': 11,
                'method': 'tools/call',
                'params': {'name': 'get_telemetry_view_status', 'arguments': {}},
            }),
        ]) + '\n'

        completed = subprocess.run(
            cmd,
            input=stdin_lines.encode('utf-8'),
            cwd=str(adopted_workspace),
            env=bridge_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10.0,
            check=True,
        )

        out_lines = [
            json.loads(line)
            for line in completed.stdout.decode('utf-8').splitlines()
            if line.strip()
        ]
        assert len(out_lines) == 2, out_lines
        assert out_lines[0]['id'] == 10 and out_lines[1]['id'] == 11
        status_obj = json.loads(out_lines[1]['result']['content'][0]['text'])
        assert Path(status_obj['workspace_dir']).resolve() == adopted_workspace.resolve()


def test_sidecar_cross_session_navigation_clears_stale_study_and_overlays(
    sidecar_instance: tuple[str, int, Path],
) -> None:
    """Switching session_url across tracks/dates/sessions clears overlays and detaches active_study unless set."""
    _, port, _ = sidecar_instance
    base_url = f'http://127.0.0.1:{port}'

    with _SimpleWsClient(port) as ws:
        assert ws.recv_json(timeout=4.0)['type'] == 'COMPANION_READY'
        assert ws.ping_pong(b'hi') == b'hi'

        # 1. Open PFI session with study & overlay
        pfi_res = _mcp_tool_call(
            base_url,
            101,
            'set_telemetry_view',
            {
                'session_url': '/telemetry/kartsim/cadet/2026-11-20/PF%20International?session_id=18_00_practice',
                'study': '2026-11-20_pfi_eeg_eyetracker',
                'overlays': ['beta_heatmap'],
            },
        )
        assert pfi_res['active_study'] == '2026-11-20_pfi_eeg_eyetracker'
        assert pfi_res['active_overlays'] == ['beta_heatmap']

        status_pfi = _mcp_tool_call(base_url, 102, 'get_telemetry_view_status', {})
        assert status_pfi['active_study'] == '2026-11-20_pfi_eeg_eyetracker'
        assert status_pfi['active_overlays'] == ['beta_heatmap']

        # 2. Same-session update keeps active_study & active_overlays intact
        same_res = _mcp_tool_call(
            base_url,
            103,
            'set_telemetry_view',
            {
                'session_url': (
                    '/telemetry/kartsim/cadet/2026-11-20/'
                    'PF%20International?session_id=18_00_practice&tab=map'
                ),
                'dist': 120.0,
            },
        )
        assert same_res['active_study'] == '2026-11-20_pfi_eeg_eyetracker'
        assert same_res['active_overlays'] == ['beta_heatmap']

    # Drain WS frames accumulated so far and reconnect cleanly before cross-session navigation
    with _SimpleWsClient(port) as ws:
        assert ws.recv_json(timeout=4.0)['type'] == 'COMPANION_READY'
        assert ws.ping_pong(b'hi') == b'hi'

        # 3. Cross-track/date switch without study/overlays clears both
        silv_res = _mcp_tool_call(
            base_url,
            104,
            'set_telemetry_view',
            {'session_url': '/telemetry/club100_south/cadet_lw/2026-11-21/Silverstone?session_id=12_34_qualifying'},
        )
        assert silv_res['active_study'] == '' and silv_res['active_overlays'] == []

        status_silv = _mcp_tool_call(base_url, 105, 'get_telemetry_view_status', {})
        assert status_silv['active_study'] == '' and status_silv['active_overlays'] == []

        frames = [ws.recv_json(timeout=4.0), ws.recv_json(timeout=4.0)]
        sync_frames = [f for f in frames if f.get('type') == 'workspace_sync']
        jump_frames = [f for f in frames if f.get('type') == 'telemetry_jump']
        assert len(sync_frames) == 1 and sync_frames[0]['study'] == '' and sync_frames[0]['activeOverlays'] == []
        assert len(jump_frames) == 1 and jump_frames[0]['study'] == '' and jump_frames[0]['overlays'] == []

        with _SimpleWsClient(port) as ws2:
            ready_after = ws2.recv_json(timeout=4.0)
            assert ready_after['type'] == 'COMPANION_READY'
            assert ready_after['study'] == '' and ready_after['activeOverlays'] == []

        # 4. Switch session_id on same track/date -> clears both
        _mcp_tool_call(
            base_url,
            106,
            'set_telemetry_view',
            {'study': '2026-11-21_silverstone', 'overlays': ['priory_lines']},
        )
        race_res = _mcp_tool_call(
            base_url,
            107,
            'set_telemetry_view',
            {'session_url': '/telemetry/club100_south/cadet_lw/2026-11-21/Silverstone?session_id=14_15_race'},
        )
        assert race_res['active_study'] == '' and race_res['active_overlays'] == []

        # 5. Cross-session switch WITH explicit study & overlays applies them cleanly
        final_res = _mcp_tool_call(
            base_url,
            108,
            'set_telemetry_view',
            {
                'session_url': '/telemetry/club100_south/cadet_lw/2026-11-21/Silverstone?session_id=15_30_final',
                'study': '2026-11-21_silverstone_final',
                'overlays': ['exit_speed'],
            },
        )
        assert final_res['active_study'] == '2026-11-21_silverstone_final'
        assert final_res['active_overlays'] == ['exit_speed']

        # 6. Cross-session switch via POST /api/action clears stale study & overlays
        act_status, _, _ = _http_request(
            f'{base_url}/api/action',
            method='POST',
            body={'sessionUrl': '/telemetry/kartsim/cadet/2026-11-22/Lydd?session_id=10_00_practice'},
        )
        assert act_status == 200
        status_lydd = _mcp_tool_call(base_url, 109, 'get_telemetry_view_status', {})
        assert status_lydd['active_study'] == '' and status_lydd['active_overlays'] == []

        # 7. Partial specification: explicit study clears old overlays; explicit overlays detaches old study
        _mcp_tool_call(
            base_url,
            110,
            'set_telemetry_view',
            {'study': '2026-11-22_lydd_a', 'overlays': ['old_ov']},
        )
        only_study = _mcp_tool_call(
            base_url,
            111,
            'set_telemetry_view',
            {
                'session_url': '/telemetry/kartsim/cadet/2026-11-22/Lydd?session_id=11_00_race',
                'study': '2026-11-22_lydd_b',
            },
        )
        assert only_study['active_study'] == '2026-11-22_lydd_b' and only_study['active_overlays'] == []

        only_overlays = _mcp_tool_call(
            base_url,
            112,
            'set_telemetry_view',
            {
                'session_url': '/telemetry/kartsim/cadet/2026-11-22/Lydd?session_id=12_00_final',
                'overlays': ['new_ov'],
            },
        )
        assert only_overlays['active_study'] == '' and only_overlays['active_overlays'] == ['new_ov']

        # 8. Group consolidation fields (reset_groups / groups / stats_groups)
        group_cfg = [{'id': 'A', 'laps': ['10_40_practice-10'], 'visible': True}]
        group_res = _mcp_tool_call(
            base_url,
            113,
            'set_telemetry_view',
            {'reset_groups': True, 'groups': group_cfg, 'stats_groups': group_cfg},
        )
        assert group_res['action']['resetGroups'] is True
        assert group_res['action']['groups'] == group_cfg
        assert group_res['action']['statsGroups'] == group_cfg
