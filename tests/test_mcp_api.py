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

import json
from types import SimpleNamespace
from typing import Any
from flask.testing import FlaskClient
import pytest
from werkzeug.test import TestResponse
from app import app
from mcp_server import server, session_tools

TEST_API_KEY = 'test-mcp-api-key'
REMOTE_ADDR = '192.168.1.100'


@pytest.fixture
def mcp_auth(monkeypatch: pytest.MonkeyPatch) -> str:
    """Register a synthetic full-access API key without depending on keys.json."""
    fake_keys = {
        TEST_API_KEY: {
            'comment': 'MCP Test Key',
            'see_telemetry': {'leagues': ['*'], 'drivers': ['*']},
            'see_leagues': ['*'],
            'see_drivers': True,
            'manage_reports': True,
        }
    }
    monkeypatch.setattr('auth.load_keys', lambda: fake_keys)
    return TEST_API_KEY


def _post_mcp(
    client: FlaskClient,
    payload: Any = None,
    *,
    key: str | None = None,
    headers: dict[str, str] | None = None,
    remote_addr: str = REMOTE_ADDR,
    query: str = '',
    raw_data: str | None = None,
) -> TestResponse:
    path = '/api/mcp'
    if key is not None:
        extra = f'&{query.lstrip("?")}' if query else ''
        path = f'{path}?key={key}{extra}'
    elif query:
        path = f'{path}?{query.lstrip("?")}'

    req_headers = dict(headers or {})
    kwargs: dict[str, Any] = {'headers': req_headers, 'environ_base': {'REMOTE_ADDR': remote_addr}}
    if raw_data is not None:
        kwargs['data'] = raw_data
    elif payload is not None:
        kwargs['json'] = payload
    return client.post(path, **kwargs)


def test_mcp_auth_and_fastmcp_config(mcp_auth: str) -> None:
    """Verify FastMCP stateless config and auth enforcement across headers, query, Bearer, and localhost."""
    assert server.mcp.settings.stateless_http is True
    assert server.mcp.settings.json_response is True

    client = app.test_client()
    list_req = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}

    unauth_post = _post_mcp(client, list_req)
    assert unauth_post.status_code == 401
    assert 'Unauthorized' in json.loads(unauth_post.data)['error']

    unauth_get = client.get(
        '/api/mcp',
        headers={'Accept': 'text/event-stream'},
        environ_base={'REMOTE_ADDR': REMOTE_ADDR},
    )
    assert unauth_get.status_code == 401

    bad_key = _post_mcp(client, list_req, headers={'X-API-Key': 'invalid-key-12345'})
    assert bad_key.status_code == 401

    # Valid auth via X-API-Key, query ?key=, Bearer header, and localhost bypass
    for label, call_kwargs in (
        ('header', {'headers': {'X-API-Key': mcp_auth}}),
        ('query', {'key': mcp_auth}),
        ('bearer', {'headers': {'Authorization': f'Bearer {mcp_auth}'}}),
        ('localhost', {'remote_addr': '127.0.0.1'}),
    ):
        resp = _post_mcp(client, {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'}, **call_kwargs)
        assert resp.status_code == 200, label
        assert 'application/json' in resp.content_type
        assert 'brbrdb' in json.loads(resp.data)['result']['serverInfo']['name']
        assert 'Mcp-Session-Id' not in resp.headers


def test_mcp_streamable_http_lifecycle_and_methods(mcp_auth: str) -> None:
    """Verify initialize, notifications/id-less 202, ping, OPTIONS 204, and GET/HEAD/DELETE 405."""
    client = app.test_client()

    init_custom = _post_mcp(
        client,
        {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-03-26'}},
        key=mcp_auth,
        headers={'Accept': 'application/json, text/event-stream'},
    )
    assert init_custom.status_code == 200
    assert json.loads(init_custom.data)['result']['protocolVersion'] == '2025-03-26'
    assert 'Mcp-Session-Id' not in init_custom.headers

    init_default = _post_mcp(client, {'jsonrpc': '2.0', 'id': 2, 'method': 'initialize'}, key=mcp_auth)
    assert init_default.status_code == 200
    assert json.loads(init_default.data)['result']['protocolVersion'] == '2024-11-05'

    for notif_payload in (
        {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
        {'jsonrpc': '2.0', 'id': 3, 'method': 'cancelled'},
        {'jsonrpc': '2.0', 'method': 'ping'},
    ):
        notif_resp = _post_mcp(client, notif_payload, key=mcp_auth)
        assert notif_resp.status_code == 202
        assert 'Mcp-Session-Id' not in notif_resp.headers

    ping_resp = _post_mcp(client, {'jsonrpc': '2.0', 'id': 4, 'method': 'ping'}, key=mcp_auth)
    assert ping_resp.status_code == 200
    assert ping_resp.get_json()['result'] == {}

    opts_resp = client.open('/api/mcp', method='OPTIONS', environ_base={'REMOTE_ADDR': REMOTE_ADDR})
    assert opts_resp.status_code == 204
    assert opts_resp.headers.get('Allow') == 'POST, OPTIONS'
    assert opts_resp.headers.get('Access-Control-Allow-Methods') == 'POST, OPTIONS'

    for get_headers in (
        {'Accept': 'text/event-stream'},
        {'Mcp-Session-Id': 'legacy-session-id', 'Accept': 'text/event-stream'},
        {'Accept': 'application/json'},
    ):
        resp_get = client.get(
            f'/api/mcp?key={mcp_auth}', headers=get_headers, environ_base={'REMOTE_ADDR': REMOTE_ADDR}
        )
        assert resp_get.status_code == 405
        assert resp_get.headers.get('Allow') == 'POST, OPTIONS'
        assert 'application/json' in resp_get.content_type
        assert 'error' in json.loads(resp_get.data)

    resp_head = client.head(f'/api/mcp?key={mcp_auth}', environ_base={'REMOTE_ADDR': REMOTE_ADDR})
    assert resp_head.status_code == 405
    assert resp_head.headers.get('Allow') == 'POST, OPTIONS'

    for del_headers in ({}, {'Mcp-Session-Id': 'legacy-session-id'}):
        resp_del = client.delete(
            f'/api/mcp?key={mcp_auth}', headers=del_headers, environ_base={'REMOTE_ADDR': REMOTE_ADDR}
        )
        assert resp_del.status_code == 405
        assert resp_del.headers.get('Allow') == 'POST, OPTIONS'
        assert 'application/json' in resp_del.content_type


def test_mcp_content_negotiation_and_session_id_validation(mcp_auth: str) -> None:
    """Verify Accept/Content-Type checks and stateless session ID header/query validation."""
    client = app.test_client()
    ping = {'jsonrpc': '2.0', 'id': 10, 'method': 'ping'}

    for accept in ('application/json, text/event-stream', 'application/json', '*/*', 'application/*'):
        resp = _post_mcp(client, ping, key=mcp_auth, headers={'Accept': accept})
        assert resp.status_code == 200, accept
        assert 'application/json' in resp.content_type

    for bad_accept in ('text/event-stream', 'text/csv'):
        resp = _post_mcp(client, ping, key=mcp_auth, headers={'Accept': bad_accept})
        assert resp.status_code == 406, bad_accept

    for ctype in ('application/json; charset=utf-8', 'application/json-rpc'):
        rpc_ctype_resp = _post_mcp(
            client,
            key=mcp_auth,
            headers={'Content-Type': ctype},
            raw_data=json.dumps(ping),
        )
        assert rpc_ctype_resp.status_code == 200, ctype

    bad_ctype_resp = _post_mcp(
        client,
        key=mcp_auth,
        headers={'Content-Type': 'text/plain'},
        raw_data='invalid raw string',
    )
    assert bad_ctype_resp.status_code == 415

    # External worker session IDs are accepted without echoing; control/space chars -> 400
    worker_resp = _post_mcp(
        client, ping, key=mcp_auth, headers={'Mcp-Session-Id': 'worker-session-from-another-process-98765'}
    )
    assert worker_resp.status_code == 200
    assert 'Mcp-Session-Id' not in worker_resp.headers

    query_sid_resp = _post_mcp(client, ping, key=mcp_auth, query='session_id=worker-query-sid-123')
    assert query_sid_resp.status_code == 200

    bad_sid_resp = _post_mcp(
        client, ping, key=mcp_auth, headers={'Mcp-Session-Id': 'invalid session with spaces\x00'}
    )
    assert bad_sid_resp.status_code == 400
    assert bad_sid_resp.get_json()['error']['code'] == -32600


def test_mcp_jsonrpc_dispatch_and_errors(mcp_auth: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify tools/list, tools/call (text & image blocks), and JSON-RPC error codes."""
    client = app.test_client()

    # Invalid JSON & non-dict JSON -> HTTP 400 / JSON-RPC -32700
    bad_json = _post_mcp(
        client, key=mcp_auth, headers={'Content-Type': 'application/json'}, raw_data='{not-json'
    )
    assert bad_json.status_code == 400
    assert bad_json.get_json()['error']['code'] == -32700

    non_dict = _post_mcp(client, [1, 2, 3], key=mcp_auth)
    assert non_dict.status_code == 400
    assert non_dict.get_json()['error']['code'] == -32700

    missing_method = _post_mcp(client, {'jsonrpc': '2.0', 'id': 1}, key=mcp_auth)
    assert missing_method.status_code == 200
    assert missing_method.get_json()['error']['code'] == -32600

    bad_method_type = _post_mcp(client, {'jsonrpc': '2.0', 'id': 11, 'method': 123}, key=mcp_auth)
    assert bad_method_type.status_code == 200
    assert bad_method_type.get_json()['error']['code'] == -32600

    unknown_method = _post_mcp(client, {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/nope'}, key=mcp_auth)
    assert unknown_method.status_code == 200
    assert unknown_method.get_json()['error']['code'] == -32601

    list_resp = _post_mcp(client, {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/list'}, key=mcp_auth)
    assert list_resp.status_code == 200
    tools = [t['name'] for t in list_resp.get_json()['result']['tools']]
    assert {'list_sessions', 'get_track_info', 'get_telemetry_data'}.issubset(tools)

    # tools/call on get_track_info without and with geometry
    resp_compact = _post_mcp(
        client,
        {
            'jsonrpc': '2.0',
            'id': 4,
            'method': 'tools/call',
            'params': {'name': 'get_track_info', 'arguments': {'track': 'Lydd'}},
        },
        key=mcp_auth,
    )
    assert resp_compact.status_code == 200
    text_compact = resp_compact.get_json()['result']['content'][0]['text']
    assert 'Lydd Karting 2026' in text_compact
    assert 'center_line' not in text_compact
    assert 'geojson' not in text_compact

    resp_geom = _post_mcp(
        client,
        {
            'jsonrpc': '2.0',
            'id': 5,
            'method': 'tools/call',
            'params': {'name': 'get_track_info', 'arguments': {'track': 'Lydd', 'include_geometry': True}},
        },
        key=mcp_auth,
    )
    text_geom = resp_geom.get_json()['result']['content'][0]['text']
    assert 'center_line' in text_geom
    assert 'geojson' in text_geom

    # tools/call parameter validation & execution error mapping
    bad_name_resp = _post_mcp(
        client,
        {'jsonrpc': '2.0', 'id': 6, 'method': 'tools/call', 'params': {'name': 123}},
        key=mcp_auth,
    )
    assert bad_name_resp.get_json()['error']['code'] == -32602

    for bad_call_params in ([1, 2], {'name': 'get_track_info', 'arguments': ['not-a-dict']}):
        bad_params_resp = _post_mcp(
            client,
            {'jsonrpc': '2.0', 'id': 61, 'method': 'tools/call', 'params': bad_call_params},
            key=mcp_auth,
        )
        assert bad_params_resp.status_code == 200
        assert bad_params_resp.get_json()['error']['code'] == -32602

    exec_err_resp = _post_mcp(
        client,
        {
            'jsonrpc': '2.0',
            'id': 7,
            'method': 'tools/call',
            'params': {'name': 'get_track_info', 'arguments': {'track': 'NoSuchTrack999'}},
        },
        key=mcp_auth,
    )
    assert exec_err_resp.get_json()['error']['code'] == -32603

    # Image block serialization path in handle_jsonrpc_request
    async def _fake_call_tool(name: str, args: dict[str, Any]) -> list[Any]:
        return [SimpleNamespace(data='ZmFrZV9wbmc=', mimeType='image/png')]

    monkeypatch.setattr(server.mcp, 'call_tool', _fake_call_tool)
    img_resp = _post_mcp(
        client,
        {
            'jsonrpc': '2.0',
            'id': 8,
            'method': 'tools/call',
            'params': {'name': 'get_telemetry_plot', 'arguments': {}},
        },
        key=mcp_auth,
    )
    assert img_resp.status_code == 200
    assert img_resp.get_json()['result']['content'] == [
        {'type': 'image', 'data': 'ZmFrZV9wbmc=', 'mimeType': 'image/png'}
    ]


def test_telemetry_npz_endpoint_error_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify /api/telemetry/npz maps missing token and service exceptions to 403, 404, and 400."""
    client = app.test_client()

    resp_missing = client.get('/api/telemetry/npz', environ_base={'REMOTE_ADDR': REMOTE_ADDR})
    assert resp_missing.status_code == 403
    assert 'Forbidden' in resp_missing.get_json()['error']

    for exc, expected_status in (
        (PermissionError('expired'), 403),
        (FileNotFoundError('missing file'), 404),
        (ValueError('bad slice'), 400),
    ):
        def _raise(token: str, *, _exc: Exception = exc) -> tuple[bytes, dict[str, Any], str]:
            raise _exc

        monkeypatch.setattr(session_tools, 'render_telemetry_npz_from_token', _raise)
        resp = client.get('/api/telemetry/npz?token=dummy.sig', environ_base={'REMOTE_ADDR': REMOTE_ADDR})
        assert resp.status_code == expected_status
        assert 'error' in resp.get_json()
