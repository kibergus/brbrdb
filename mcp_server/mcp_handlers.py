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

"""Flask Blueprint providing stateless JSON-only Streamable HTTP MCP endpoints.

POST /api/mcp returns application/json responses with no session tracking
(compatible with multi-worker environments and idle gaps behind reverse proxies).
GET, HEAD, and DELETE /api/mcp return 405 Method Not Allowed because no
standalone SSE notification stream or stateful sessions are maintained.
"""
from __future__ import annotations
import asyncio
import json
import re
from typing import Any
from flask import Blueprint, request, make_response, Response
from mcp_server import server, session_tools


mcp_blueprint = Blueprint('mcp', __name__)

SESSION_ID_PATTERN = re.compile(r'^[\x21-\x7E]+$')
ALLOWED_MCP_METHODS = 'POST, OPTIONS'


def _make_jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    """Helper to build a standard JSON-RPC 2.0 error response dict."""
    return {
        'jsonrpc': '2.0',
        'id': req_id,
        'error': {'code': code, 'message': message}
    }


def _extract_session_id() -> str | None:
    """Extract MCP session ID from request headers or query parameters."""
    return (
        request.headers.get('mcp-session-id')
        or request.headers.get('Mcp-Session-Id')
        or request.args.get('session_id')
        or request.args.get('mcp_session_id')
    )


def _accepts_json(accept_header: str | None) -> bool:
    """Check if client accepts application/json."""
    if not accept_header:
        return True
    types = [t.strip().split(';')[0].lower() for t in accept_header.split(',')]
    return any(t in ('application/json', '*/*', 'application/*') for t in types)


def _make_mcp_response(
    data: dict[str, Any] | None,
    status_code: int = 200,
) -> Response:
    """Format and return a stateless JSON HTTP response."""
    if data is None:
        return make_response('', status_code)

    return make_response(json.dumps(data), status_code, {'Content-Type': 'application/json'})


def handle_jsonrpc_request(req_data: dict[str, Any]) -> dict[str, Any] | None:
    """Process an incoming MCP JSON-RPC 2.0 message and return JSON-RPC response."""
    req_id = req_data.get('id')
    method = req_data.get('method')
    raw_params = req_data.get('params')

    if not isinstance(method, str) or not method:
        return _make_jsonrpc_error(req_id, -32600, 'Invalid Request: missing or invalid method')

    if method.startswith('notifications/') or method == 'cancelled' or 'id' not in req_data:
        return None

    if method == 'initialize':
        client_version = (
            raw_params.get('protocolVersion', '2024-11-05')
            if isinstance(raw_params, dict)
            else '2024-11-05'
        )
        return {
            'jsonrpc': '2.0',
            'id': req_id,
            'result': {
                'protocolVersion': client_version,
                'capabilities': {
                    'tools': {}
                },
                'serverInfo': {
                    'name': 'brbrdb',
                    'version': '1.0.0'
                }
            }
        }
    elif method == 'ping':
        return {
            'jsonrpc': '2.0',
            'id': req_id,
            'result': {}
        }
    elif method == 'tools/list':
        tools = asyncio.run(server.mcp.list_tools())
        tools_out = []
        for t in tools:
            tools_out.append({
                'name': t.name,
                'description': t.description,
                'inputSchema': t.inputSchema
            })
        return {
            'jsonrpc': '2.0',
            'id': req_id,
            'result': {
                'tools': tools_out
            }
        }
    elif method == 'tools/call':
        if raw_params is not None and not isinstance(raw_params, dict):
            return _make_jsonrpc_error(req_id, -32602, "Invalid params: 'params' must be an object")
        call_params = raw_params or {}
        tool_name = call_params.get('name')
        if not isinstance(tool_name, str):
            return _make_jsonrpc_error(req_id, -32602, "Invalid params: 'name' must be a string")
        raw_args = call_params.get('arguments')
        if raw_args is not None and not isinstance(raw_args, dict):
            return _make_jsonrpc_error(req_id, -32602, "Invalid params: 'arguments' must be an object")
        tool_args = raw_args or {}
        try:
            call_res = asyncio.run(server.mcp.call_tool(tool_name, tool_args))

            res = call_res[0] if isinstance(call_res, tuple) else call_res
            content_list = []
            if isinstance(res, (list, tuple)):
                for c in res:
                    if hasattr(c, 'text'):
                        content_list.append({'type': 'text', 'text': getattr(c, 'text')})
                    elif hasattr(c, 'data'):
                        content_list.append({
                            'type': 'image',
                            'data': getattr(c, 'data'),
                            'mimeType': getattr(c, 'mimeType', 'image/png')
                        })
            return {
                'jsonrpc': '2.0',
                'id': req_id,
                'result': {
                    'content': content_list
                }
            }
        except Exception as e:
            return _make_jsonrpc_error(req_id, -32603, str(e))
    else:
        return _make_jsonrpc_error(req_id, -32601, f'Method not found: {method}')


@mcp_blueprint.route('/api/mcp', methods=['GET', 'POST', 'DELETE', 'OPTIONS'])
def mcp_endpoint() -> Response:
    """Stateless JSON-only Streamable HTTP transport endpoint for MCP protocol."""
    if request.method == 'OPTIONS':
        resp = make_response('', 204)
        resp.headers['Allow'] = ALLOWED_MCP_METHODS
        resp.headers['Access-Control-Allow-Methods'] = ALLOWED_MCP_METHODS
        resp.headers['Access-Control-Allow-Headers'] = (
            'Content-Type, Accept, Mcp-Session-Id, Mcp-Protocol-Version, X-API-Key, Authorization'
        )
        return resp

    if request.method in ('GET', 'HEAD'):
        err = _make_jsonrpc_error(None, -32000, 'Method Not Allowed: Standalone SSE stream is not supported')
        return make_response(
            json.dumps(err),
            405,
            {'Content-Type': 'application/json', 'Allow': ALLOWED_MCP_METHODS},
        )

    if request.method == 'DELETE':
        err = _make_jsonrpc_error(
            None,
            -32000,
            'Method Not Allowed: Session termination is not supported in stateless mode',
        )
        return make_response(
            json.dumps(err),
            405,
            {'Content-Type': 'application/json', 'Allow': ALLOWED_MCP_METHODS},
        )

    session_id = _extract_session_id()
    if session_id and not SESSION_ID_PATTERN.fullmatch(session_id):
        return make_response(
            json.dumps(_make_jsonrpc_error(None, -32600, 'Bad Request: Invalid session ID format')),
            400,
            {'Content-Type': 'application/json'},
        )

    # POST handling
    post_accept = request.headers.get('Accept')
    if post_accept and not _accepts_json(post_accept):
        return make_response(
            'Not Acceptable: Client must accept application/json',
            406,
            {'Content-Type': 'text/plain'},
        )

    content_type = request.headers.get('Content-Type', '')
    if content_type and not any(content_type.startswith(t) for t in ('application/json', 'application/json-rpc')):
        return make_response(
            'Unsupported Media Type: Content-Type must be application/json',
            415,
            {'Content-Type': 'text/plain'},
        )

    data = request.get_json(force=True, silent=True)
    if data is None or not isinstance(data, dict):
        return make_response(
            json.dumps(_make_jsonrpc_error(None, -32700, 'Parse error: Invalid JSON')),
            400,
            {'Content-Type': 'application/json'},
        )

    resp_data = handle_jsonrpc_request(data)
    if resp_data is None:
        return _make_mcp_response(None, status_code=202)

    return _make_mcp_response(resp_data, status_code=200)


@mcp_blueprint.route('/api/telemetry/npz', methods=['GET'])
def telemetry_npz_endpoint() -> Response:
    """Stateless HMAC-signed telemetry .npz download endpoint."""
    token = request.args.get('token', '').strip()
    if not token:
        return make_response(
            json.dumps({'error': 'Forbidden: Missing or invalid token.'}),
            403,
            {'Content-Type': 'application/json'},
        )

    try:
        npz_bytes, meta_dict, etag = session_tools.render_telemetry_npz_from_token(token)
    except PermissionError as exc:
        return make_response(
            json.dumps({'error': f'Forbidden: {exc}'}),
            403,
            {'Content-Type': 'application/json'},
        )
    except FileNotFoundError as exc:
        return make_response(
            json.dumps({'error': str(exc)}),
            404,
            {'Content-Type': 'application/json'},
        )
    except ValueError as exc:
        return make_response(
            json.dumps({'error': str(exc)}),
            400,
            {'Content-Type': 'application/json'},
        )

    safe_date = re.sub(r'[^A-Za-z0-9._-]+', '_', str(meta_dict.get('date') or '')).strip('_') or 'session'
    safe_sid = re.sub(r'[^A-Za-z0-9._-]+', '_', str(meta_dict.get('session_id') or '')).strip('_') or 'telemetry'
    filename = f'{safe_date}_{safe_sid}.npz'

    resp = make_response(npz_bytes, 200)
    resp.headers['Content-Type'] = 'application/x-npz'
    resp.headers['Content-Disposition'] = f'attachment; filename="{filename}"'
    resp.headers['Content-Length'] = str(len(npz_bytes))
    resp.headers['ETag'] = f'"{etag}"'
    resp.headers['Cache-Control'] = f'private, max-age={session_tools.DEFAULT_NPZ_TTL_S}'
    return resp
