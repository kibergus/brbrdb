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
from app import app
from mcp_server import server


def test_mcp_fastmcp_stateless_json_config() -> None:
    assert server.mcp.settings.stateless_http is True
    assert server.mcp.settings.json_response is True


def test_mcp_unauthorized_access() -> None:
    client = app.test_client()
    response = client.post('/api/mcp', json={
        'jsonrpc': '2.0',
        'id': 1,
        'method': 'tools/list'
    }, environ_base={'REMOTE_ADDR': '192.168.1.100'})
    assert response.status_code == 401
    data = json.loads(response.data)
    assert 'error' in data
    assert 'Unauthorized' in data['error']

    get_response = client.get(
        '/api/mcp',
        headers={'Accept': 'text/event-stream'},
        environ_base={'REMOTE_ADDR': '192.168.1.100'},
    )
    assert get_response.status_code == 401


def test_mcp_invalid_api_key() -> None:
    client = app.test_client()
    response = client.post('/api/mcp', headers={
        'X-API-Key': 'invalid-key-12345'
    }, json={
        'jsonrpc': '2.0',
        'id': 1,
        'method': 'tools/list'
    }, environ_base={'REMOTE_ADDR': '192.168.1.100'})
    assert response.status_code == 401


def test_mcp_valid_api_key_header() -> None:
    client = app.test_client()
    valid_key = 'ba9d82ef-9d53-4a46-81fa-72c6da096ba5'

    response = client.post('/api/mcp', headers={
        'X-API-Key': valid_key
    }, json={
        'jsonrpc': '2.0',
        'id': 1,
        'method': 'initialize'
    }, environ_base={'REMOTE_ADDR': '192.168.1.100'})
    assert response.status_code == 200
    assert 'application/json' in response.content_type
    res_data = json.loads(response.data)
    assert 'brbrdb' in res_data['result']['serverInfo']['name']
    assert 'Mcp-Session-Id' not in response.headers


def test_mcp_valid_api_key_query_param() -> None:
    client = app.test_client()
    valid_key = 'ba9d82ef-9d53-4a46-81fa-72c6da096ba5'

    response = client.post(f'/api/mcp?key={valid_key}', json={
        'jsonrpc': '2.0',
        'id': 2,
        'method': 'tools/list'
    }, environ_base={'REMOTE_ADDR': '192.168.1.100'})
    assert response.status_code == 200
    res_data = json.loads(response.data)
    tools = [t['name'] for t in res_data['result']['tools']]
    assert 'list_sessions' in tools
    assert 'get_track_info' in tools


def test_mcp_tool_call_over_http() -> None:
    client = app.test_client()
    valid_key = 'ba9d82ef-9d53-4a46-81fa-72c6da096ba5'

    response = client.post(f'/api/mcp?key={valid_key}', json={
        'jsonrpc': '2.0',
        'id': 3,
        'method': 'tools/call',
        'params': {
            'name': 'get_track_info',
            'arguments': {
                'track': 'Lydd'
            }
        }
    }, environ_base={'REMOTE_ADDR': '192.168.1.100'})
    assert response.status_code == 200
    res_data = json.loads(response.data)
    assert 'result' in res_data
    content = res_data['result']['content']
    assert len(content) > 0
    assert 'Lydd Karting 2026' in content[0]['text']
    assert 'center_line' not in content[0]['text']
    assert 'geojson' not in content[0]['text']

    response_geom = client.post(f'/api/mcp?key={valid_key}', json={
        'jsonrpc': '2.0',
        'id': 4,
        'method': 'tools/call',
        'params': {
            'name': 'get_track_info',
            'arguments': {
                'track': 'Lydd',
                'include_geometry': True
            }
        }
    }, environ_base={'REMOTE_ADDR': '192.168.1.100'})
    assert response_geom.status_code == 200
    res_geom_data = json.loads(response_geom.data)
    content_geom = res_geom_data['result']['content']
    assert 'center_line' in content_geom[0]['text']
    assert 'geojson' in content_geom[0]['text']


def test_mcp_streamable_http_session_lifecycle() -> None:
    client = app.test_client()
    valid_key = 'ba9d82ef-9d53-4a46-81fa-72c6da096ba5'

    # 1. Initialize via stateless POST /api/mcp -> 200 JSON, no Mcp-Session-Id
    resp_init = client.post(
        f'/api/mcp?key={valid_key}',
        headers={'Accept': 'application/json, text/event-stream'},
        json={
            'jsonrpc': '2.0',
            'id': 1,
            'method': 'initialize',
            'params': {
                'protocolVersion': '2025-03-26'
            }
        },
        environ_base={'REMOTE_ADDR': '192.168.1.100'},
    )
    assert resp_init.status_code == 200
    assert 'application/json' in resp_init.content_type
    data_init = json.loads(resp_init.data)
    assert data_init['result']['protocolVersion'] == '2025-03-26'
    assert 'Mcp-Session-Id' not in resp_init.headers

    # 2. Send initialized notification without Mcp-Session-Id -> 202 Accepted
    resp_notif = client.post(
        f'/api/mcp?key={valid_key}',
        json={
            'jsonrpc': '2.0',
            'method': 'notifications/initialized'
        },
        environ_base={'REMOTE_ADDR': '192.168.1.100'},
    )
    assert resp_notif.status_code == 202
    assert 'Mcp-Session-Id' not in resp_notif.headers

    # 3. Ping without Mcp-Session-Id -> 200 JSON
    resp_ping = client.post(
        f'/api/mcp?key={valid_key}',
        json={
            'jsonrpc': '2.0',
            'id': 2,
            'method': 'ping'
        },
        environ_base={'REMOTE_ADDR': '192.168.1.100'},
    )
    assert resp_ping.status_code == 200
    assert 'application/json' in resp_ping.content_type
    assert 'Mcp-Session-Id' not in resp_ping.headers

    # 4. GET /api/mcp (standalone SSE stream not offered) -> 405 Method Not Allowed
    for get_headers in (
        {'Accept': 'text/event-stream'},
        {'Mcp-Session-Id': 'legacy-session-id', 'Accept': 'text/event-stream'},
        {'Accept': 'application/json'},
    ):
        resp_get = client.get(
            f'/api/mcp?key={valid_key}',
            headers=get_headers,
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        )
        assert resp_get.status_code == 405
        assert resp_get.headers.get('Allow') == 'POST, OPTIONS'
        assert 'application/json' in resp_get.content_type
        err_get = json.loads(resp_get.data)
        assert 'error' in err_get

    # 5. HEAD /api/mcp -> 405 Method Not Allowed
    resp_head = client.head(
        f'/api/mcp?key={valid_key}',
        environ_base={'REMOTE_ADDR': '192.168.1.100'},
    )
    assert resp_head.status_code == 405
    assert resp_head.headers.get('Allow') == 'POST, OPTIONS'

    # 6. DELETE /api/mcp -> 405 Method Not Allowed (stateless mode)
    for del_headers in (
        {},
        {'Mcp-Session-Id': 'legacy-session-id'},
    ):
        resp_del = client.delete(
            f'/api/mcp?key={valid_key}',
            headers=del_headers,
            environ_base={'REMOTE_ADDR': '192.168.1.100'},
        )
        assert resp_del.status_code == 405
        assert resp_del.headers.get('Allow') == 'POST, OPTIONS'
        assert 'application/json' in resp_del.content_type


def test_mcp_streamable_http_content_negotiation() -> None:
    client = app.test_client()
    valid_key = 'ba9d82ef-9d53-4a46-81fa-72c6da096ba5'

    # POST with Accept: application/json, text/event-stream -> JSON response
    resp_dual = client.post(
        f'/api/mcp?key={valid_key}',
        headers={'Accept': 'application/json, text/event-stream'},
        json={
            'jsonrpc': '2.0',
            'id': 10,
            'method': 'ping'
        },
        environ_base={'REMOTE_ADDR': '192.168.1.100'},
    )
    assert resp_dual.status_code == 200
    assert 'application/json' in resp_dual.content_type
    assert resp_dual.get_json()['result'] == {}

    # POST with Accept: application/json -> JSON format response
    resp_json = client.post(
        f'/api/mcp?key={valid_key}',
        headers={'Accept': 'application/json'},
        json={
            'jsonrpc': '2.0',
            'id': 11,
            'method': 'ping'
        },
        environ_base={'REMOTE_ADDR': '192.168.1.100'},
    )
    assert resp_json.status_code == 200
    assert 'application/json' in resp_json.content_type

    # POST with Accept: text/event-stream only -> 406 Not Acceptable in JSON-only mode
    resp_sse_only = client.post(
        f'/api/mcp?key={valid_key}',
        headers={'Accept': 'text/event-stream'},
        json={
            'jsonrpc': '2.0',
            'id': 12,
            'method': 'ping'
        },
        environ_base={'REMOTE_ADDR': '192.168.1.100'},
    )
    assert resp_sse_only.status_code == 406

    # POST with unsupported Accept header -> 406 Not Acceptable
    resp_not_acceptable = client.post(
        f'/api/mcp?key={valid_key}',
        headers={'Accept': 'text/csv'},
        json={
            'jsonrpc': '2.0',
            'id': 13,
            'method': 'ping'
        },
        environ_base={'REMOTE_ADDR': '192.168.1.100'},
    )
    assert resp_not_acceptable.status_code == 406

    # POST with unsupported Content-Type -> 415 Unsupported Media Type
    resp_bad_ctype = client.post(
        f'/api/mcp?key={valid_key}',
        headers={'Content-Type': 'text/plain'},
        data='invalid raw string',
        environ_base={'REMOTE_ADDR': '192.168.1.100'},
    )
    assert resp_bad_ctype.status_code == 415

    # OPTIONS /api/mcp -> 204 No Content with CORS and Allow headers
    resp_options = client.open(
        '/api/mcp',
        method='OPTIONS',
        environ_base={'REMOTE_ADDR': '192.168.1.100'},
    )
    assert resp_options.status_code == 204
    assert resp_options.headers.get('Allow') == 'POST, OPTIONS'
    assert resp_options.headers.get('Access-Control-Allow-Methods') == 'POST, OPTIONS'


def test_mcp_streamable_http_stateless_multi_worker() -> None:
    client = app.test_client()
    valid_key = 'ba9d82ef-9d53-4a46-81fa-72c6da096ba5'

    # Any valid session ID from another worker is accepted in stateless mode without echoing it
    worker_session_id = 'worker-session-from-another-process-98765'
    resp_post = client.post(
        f'/api/mcp?key={valid_key}',
        headers={'Mcp-Session-Id': worker_session_id},
        json={
            'jsonrpc': '2.0',
            'id': 20,
            'method': 'ping'
        },
        environ_base={'REMOTE_ADDR': '192.168.1.100'},
    )
    assert resp_post.status_code == 200
    assert 'application/json' in resp_post.content_type
    assert 'Mcp-Session-Id' not in resp_post.headers

    # Invalid session ID format (non-ASCII / control chars) -> 400 Bad Request
    resp_invalid_id = client.post(
        f'/api/mcp?key={valid_key}',
        headers={'Mcp-Session-Id': 'invalid session with spaces\x00'},
        json={
            'jsonrpc': '2.0',
            'id': 21,
            'method': 'ping'
        },
        environ_base={'REMOTE_ADDR': '192.168.1.100'},
    )
    assert resp_invalid_id.status_code == 400
