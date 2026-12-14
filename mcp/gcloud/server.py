#!/usr/bin/env python3
"""UDMI gcloud MCP Server (Streamable HTTP, MCP 2025-03-26).

Exposes the host-installed `gcloud` CLI over the canonical MCP Streamable HTTP
transport (`POST /mcp`, `DELETE /mcp`, plus `GET /health` for liveness probes).
Authentication for remote deployments is delegated to the outer transport layer
(Cloud Run IAM, IAP, or SSH tunnel), and `gcloud` uses server-side ambient GCP
credentials.
"""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import secrets
import signal
import sys
import threading
import time
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple
import urllib.parse

from mcp.gcloud.provider import (
    DEFAULT_MAX_OUTPUT_BYTES,
    DEFAULT_TIMEOUT_SEC,
    GcloudProvider,
    MAX_TIMEOUT_SEC,
)


SERVER_NAME = "udmi-gcloud"
SERVER_VERSION = "1.0.0"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8089
MAX_REQUEST_BODY_BYTES = 16 * 1024 * 1024  # 16 MiB

_RUN_GCLOUD_ALLOWED_ARGS: FrozenSet[str] = frozenset(
    {
        "args",
        "project",
        "format",
        "impersonate_service_account",
        "configuration",
        "stdin",
        "timeout_sec",
    }
)
_GCLOUD_STATUS_ALLOWED_ARGS: FrozenSet[str] = frozenset({"timeout_sec"})

MCP_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "run_gcloud",
        "description": (
            "Execute a gcloud CLI command on the server host using a structured "
            "argument list (no shell interpretation). Do not include the leading "
            "'gcloud' executable in 'args'. Non-interactive prompts and ANSI colors "
            "are disabled automatically."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "description": (
                        "Subcommand and flags passed directly to gcloud as argv "
                        "(e.g. ['projects', 'list'] or ['compute', 'instances', 'list'])."
                    ),
                },
                "project": {
                    "type": "string",
                    "description": "Optional GCP project ID passed as --project=<project>.",
                },
                "format": {
                    "type": "string",
                    "description": (
                        "Optional output format passed as --format=<format> "
                        "(e.g. 'json', 'yaml', 'table(...)', 'value(...)')."
                    ),
                },
                "impersonate_service_account": {
                    "type": "string",
                    "description": (
                        "Optional service account email passed as "
                        "--impersonate-service-account=<email>."
                    ),
                },
                "configuration": {
                    "type": "string",
                    "description": (
                        "Optional named gcloud configuration passed as "
                        "--configuration=<name>."
                    ),
                },
                "stdin": {
                    "type": "string",
                    "description": (
                        "Optional UTF-8 text supplied to gcloud standard input "
                        "(e.g. for flags accepting '-' as an input file)."
                    ),
                },
                "timeout_sec": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": (
                        "Optional command timeout in seconds (defaults to server "
                        "configured default; bounded by server max timeout)."
                    ),
                },
            },
            "required": ["args"],
            "additionalProperties": False,
        },
        "annotations": {
            "title": "Run gcloud Command",
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": True,
        },
    },
    {
        "name": "gcloud_status",
        "description": (
            "Inspect the remote server's gcloud SDK version, binary path, active "
            "account, active project, configuration directory, and installed components."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "timeout_sec": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": "Optional timeout in seconds for gcloud info.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": {
            "title": "Inspect gcloud Status",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
]


def _jsonrpc_error(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    """Construct a JSON-RPC 2.0 error response dictionary."""
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def _is_localhost_origin(origin: str) -> bool:
    """Return True if Origin refers to a localhost / loopback authority."""
    try:
        parsed = urllib.parse.urlparse(origin)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    return parsed.hostname in ("localhost", "127.0.0.1", "::1")


def _validate_origin(origin: Optional[str], allowed_origins: FrozenSet[str]) -> bool:
    """Validate incoming HTTP Origin header against DNS rebinding policy."""
    if not origin:
        return True
    if "*" in allowed_origins:
        return True
    if origin in allowed_origins:
        return True
    return _is_localhost_origin(origin)


def _select_response_content_type(accept_header: Optional[str]) -> Optional[str]:
    """Select response media type from Accept header, or None for 406."""
    if not accept_header or not accept_header.strip():
        return "application/json"

    accepted: List[str] = []
    for raw_part in accept_header.split(","):
        media_type = raw_part.split(";", 1)[0].strip().lower()
        if media_type:
            accepted.append(media_type)

    if not accepted:
        return "application/json"

    for candidate in ("application/json", "application/*", "*/*"):
        if candidate in accepted:
            return "application/json"
    if "text/event-stream" in accepted or "text/*" in accepted:
        return "text/event-stream"
    return None


class SessionStore:
    """Thread-safe MCP Streamable HTTP session registry."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: Dict[str, Dict[str, Any]] = {}

    def create(self, protocol_version: str) -> str:
        """Create and register a new session ID."""
        session_id = secrets.token_hex(16)
        with self._lock:
            self._sessions[session_id] = {
                "created_at": time.time(),
                "protocol_version": protocol_version,
                "initialized": False,
            }
        return session_id

    def get(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Return session metadata if active, else None."""
        with self._lock:
            session = self._sessions.get(session_id)
            return dict(session) if session is not None else None

    def mark_initialized(self, session_id: str) -> None:
        """Record that the client completed notifications/initialized."""
        with self._lock:
            if session_id in self._sessions:
                self._sessions[session_id]["initialized"] = True

    def delete(self, session_id: str) -> bool:
        """Terminate an active session; return True if it existed."""
        with self._lock:
            return self._sessions.pop(session_id, None) is not None


class GcloudMcpServer:
    """Core MCP JSON-RPC 2.0 dispatcher for gcloud."""

    def __init__(self, provider: Optional[GcloudProvider] = None):
        self.provider = provider or GcloudProvider()
        self.sessions = SessionStore()

    def negotiate_protocol_version(self, requested: Optional[str]) -> str:
        """Select a supported MCP protocol version per spec negotiation rules."""
        if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
            return requested
        return DEFAULT_PROTOCOL_VERSION

    def handle_request(
        self,
        req: Dict[str, Any],
        session_id: Optional[str] = None,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
        """Handle a single JSON-RPC 2.0 message.

        Returns:
            Tuple of (jsonrpc_response_or_none, new_or_active_session_id, protocol_version).
        """
        if not isinstance(req, dict):
            return (
                _jsonrpc_error(None, -32600, "Invalid Request: expected JSON object."),
                session_id,
                None,
            )

        if req.get("jsonrpc") != "2.0":
            return (
                _jsonrpc_error(
                    req.get("id"),
                    -32600,
                    "Invalid Request: 'jsonrpc' must be '2.0'.",
                ),
                session_id,
                None,
            )

        has_id = "id" in req
        req_id = req.get("id")
        method = req.get("method")

        # Client JSON-RPC response (result/error without method): accept with no reply
        if method is None:
            if "result" in req or "error" in req:
                return None, session_id, None
            return (
                _jsonrpc_error(req_id, -32600, "Invalid Request: missing 'method'."),
                session_id,
                None,
            )

        if not isinstance(method, str) or not method:
            return (
                _jsonrpc_error(req_id, -32600, "Invalid Request: 'method' must be a non-empty string."),
                session_id,
                None,
            )

        params = req.get("params")
        if params is None:
            params = {}
        elif not isinstance(params, dict):
            if not has_id:
                return None, session_id, None
            return (
                _jsonrpc_error(req_id, -32602, "Invalid params: expected JSON object."),
                session_id,
                None,
            )

        # Notifications carry no id and must not receive a JSON-RPC response
        if not has_id:
            if method == "notifications/initialized" and session_id:
                self.sessions.mark_initialized(session_id)
            return None, session_id, None

        if method == "initialize":
            negotiated = self.negotiate_protocol_version(params.get("protocolVersion"))
            new_session_id = self.sessions.create(negotiated)
            response = {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": negotiated,
                    "capabilities": {
                        "tools": {"listChanged": False},
                    },
                    "serverInfo": {
                        "name": SERVER_NAME,
                        "version": SERVER_VERSION,
                    },
                    "instructions": (
                        "Use 'run_gcloud' with a structured argv list (excluding the leading "
                        "'gcloud' executable) to execute gcloud commands on the server host. "
                        "Use 'gcloud_status' to inspect the server's SDK version, active "
                        "account, active project, and installed components."
                    ),
                },
            }
            return response, new_session_id, negotiated

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}, session_id, None

        if method == "tools/list":
            return (
                {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}},
                session_id,
                None,
            )

        if method == "tools/call":
            return self._handle_tools_call(req_id, params), session_id, None

        return (
            _jsonrpc_error(req_id, -32601, f"Method not found: {method}"),
            session_id,
            None,
        )

    def _handle_tools_call(
        self, req_id: Any, params: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Validate and dispatch an MCP tools/call invocation."""
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            return _jsonrpc_error(
                req_id, -32602, "Invalid params: 'name' must be a non-empty string."
            )

        raw_args = params.get("arguments")
        if raw_args is None:
            tool_args: Dict[str, Any] = {}
        elif isinstance(raw_args, dict):
            tool_args = raw_args
        else:
            return _jsonrpc_error(
                req_id, -32602, "Invalid params: 'arguments' must be a JSON object."
            )

        if tool_name == "run_gcloud":
            unknown = sorted(set(tool_args.keys()) - _RUN_GCLOUD_ALLOWED_ARGS)
            if unknown:
                return _jsonrpc_error(
                    req_id,
                    -32602,
                    f"Invalid arguments for 'run_gcloud': unexpected parameter(s) {', '.join(unknown)}.",
                )
            if "args" not in tool_args:
                return _jsonrpc_error(
                    req_id, -32602, "Invalid arguments for 'run_gcloud': missing required parameter 'args'."
                )
            try:
                result = self.provider.run_gcloud(
                    args=tool_args["args"],
                    project=tool_args.get("project"),
                    output_format=tool_args.get("format"),
                    impersonate_service_account=tool_args.get(
                        "impersonate_service_account"
                    ),
                    configuration=tool_args.get("configuration"),
                    stdin=tool_args.get("stdin"),
                    timeout_sec=tool_args.get("timeout_sec"),
                )
            except ValueError as exc:
                return _jsonrpc_error(req_id, -32602, str(exc))
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": f"Error executing run_gcloud: {exc}"}
                        ],
                        "isError": True,
                    },
                }

            is_error = bool(result["timed_out"] or result["exit_code"] != 0)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {"type": "text", "text": json.dumps(result, indent=2)}
                    ],
                    "isError": is_error,
                },
            }

        if tool_name == "gcloud_status":
            unknown = sorted(set(tool_args.keys()) - _GCLOUD_STATUS_ALLOWED_ARGS)
            if unknown:
                return _jsonrpc_error(
                    req_id,
                    -32602,
                    f"Invalid arguments for 'gcloud_status': unexpected parameter(s) {', '.join(unknown)}.",
                )
            try:
                status_data = self.provider.gcloud_status(
                    timeout_sec=tool_args.get("timeout_sec")
                )
            except ValueError as exc:
                return _jsonrpc_error(req_id, -32602, str(exc))
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": f"Error executing gcloud_status: {exc}"}
                        ],
                        "isError": True,
                    },
                }

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {"type": "text", "text": json.dumps(status_data, indent=2)}
                    ],
                    "isError": False,
                },
            }

        return _jsonrpc_error(req_id, -32602, f"Unknown tool: {tool_name}")


class GcloudHttpServer(ThreadingHTTPServer):
    """ThreadingHTTPServer bound to a specific GcloudMcpServer instance."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        mcp_server: GcloudMcpServer,
        allowed_origins: Optional[Iterable[str]] = None,
    ):
        self.mcp_server = mcp_server
        self.allowed_origins: FrozenSet[str] = frozenset(
            o.strip() for o in (allowed_origins or []) if o and o.strip()
        )
        super().__init__(server_address, GcloudMcpHttpHandler)


class GcloudMcpHttpHandler(BaseHTTPRequestHandler):
    """HTTP/1.1 handler implementing MCP 2025-03-26 Streamable HTTP on /mcp."""

    protocol_version = "HTTP/1.1"
    server: GcloudHttpServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # pylint: disable=redefined-builtin
        """Suppress noisy default HTTP access logs."""

    def _send_cors_headers(self) -> None:
        origin = self.headers.get("Origin")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS, HEAD")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version",
        )
        self.send_header(
            "Access-Control-Expose-Headers",
            "Mcp-Session-Id, MCP-Protocol-Version",
        )

    def _send_json_bytes(
        self,
        payload: Any,
        status: int = 200,
        extra_headers: Optional[Dict[str, str]] = None,
        is_head: bool = False,
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if status >= 400:
            self.close_connection = True
            self.send_header("Connection", "close")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self._send_cors_headers()
        self.end_headers()
        if not is_head:
            self.wfile.write(body)

    def _send_sse_json(
        self,
        payload: Any,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        frame = f"event: message\ndata: {json.dumps(payload)}\n\n".encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(frame)))
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(frame)

    def _send_empty(
        self,
        status: int,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self._send_cors_headers()
        self.end_headers()

    def _check_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if not _validate_origin(origin, self.server.allowed_origins):
            self._send_json_bytes(
                {"error": f"Forbidden Origin header: {origin}"},
                status=403,
            )
            return False
        return True

    def _check_protocol_version_header(self) -> bool:
        proto_header = self.headers.get("MCP-Protocol-Version")
        if proto_header and proto_header not in SUPPORTED_PROTOCOL_VERSIONS:
            self._send_json_bytes(
                {
                    "error": (
                        f"Unsupported MCP-Protocol-Version '{proto_header}'. "
                        f"Supported versions: {', '.join(SUPPORTED_PROTOCOL_VERSIONS)}."
                    )
                },
                status=400,
            )
            return False
        return True

    def _read_request_body(self) -> Tuple[Optional[bytes], Optional[Tuple[int, str]]]:
        """Read HTTP request body supporting Content-Length and chunked transfer."""
        transfer_encoding = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer_encoding:
            chunks = bytearray()
            while True:
                line = self.rfile.readline()
                if not line:
                    return None, (400, "Malformed chunked request body.")
                size_str = line.split(b";", 1)[0].strip()
                try:
                    chunk_size = int(size_str, 16)
                except ValueError:
                    return None, (400, "Invalid chunk size in request body.")
                if chunk_size == 0:
                    # Consume trailing headers until blank line
                    while True:
                        trailer = self.rfile.readline()
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                if len(chunks) + chunk_size > MAX_REQUEST_BODY_BYTES:
                    return None, (413, "Request body exceeds maximum allowed size.")
                data = self.rfile.read(chunk_size)
                if len(data) != chunk_size:
                    return None, (400, "Unexpected EOF in chunked request body.")
                chunks.extend(data)
                crlf = self.rfile.readline()
                if crlf not in (b"\r\n", b"\n"):
                    return None, (400, "Invalid chunk terminator in request body.")
            return bytes(chunks), None

        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return None, (400, "Missing Content-Length header.")
        try:
            content_len = int(raw_len)
        except ValueError:
            return None, (400, "Invalid Content-Length header.")
        if content_len < 0:
            return None, (400, "Negative Content-Length header.")
        if content_len > MAX_REQUEST_BODY_BYTES:
            return None, (413, "Request body exceeds maximum allowed size.")
        return self.rfile.read(content_len), None

    def do_OPTIONS(self) -> None:
        if not self._check_origin():
            return
        path = urllib.parse.urlparse(self.path).path
        if path not in ("/mcp", "/health"):
            self._send_json_bytes({"error": "Not Found"}, status=404)
            return
        self._send_empty(204)

    def do_HEAD(self) -> None:
        self._handle_get(is_head=True)

    def do_GET(self) -> None:
        self._handle_get(is_head=False)

    def _handle_get(self, is_head: bool) -> None:
        if not self._check_origin():
            return
        path = urllib.parse.urlparse(self.path).path

        if path == "/health":
            health_data = self.server.mcp_server.provider.health()
            status = 200 if health_data.get("status") == "UP" else 503
            self._send_json_bytes(health_data, status=status, is_head=is_head)
            return

        if path == "/mcp":
            if not self._check_protocol_version_header():
                return
            session_id = self.headers.get("Mcp-Session-Id")
            if session_id and self.server.mcp_server.sessions.get(session_id) is None:
                self._send_json_bytes(
                    {"error": "Unknown or terminated MCP session."},
                    status=404,
                    is_head=is_head,
                )
                return
            self._send_json_bytes(
                {
                    "error": (
                        "Standalone server-initiated SSE stream is not offered at GET /mcp; "
                        "use POST /mcp for MCP JSON-RPC requests."
                    )
                },
                status=405,
                extra_headers={"Allow": "POST, DELETE, OPTIONS"},
                is_head=is_head,
            )
            return

        self._send_json_bytes({"error": "Not Found"}, status=404, is_head=is_head)

    def do_DELETE(self) -> None:
        if not self._check_origin():
            return
        path = urllib.parse.urlparse(self.path).path
        if path != "/mcp":
            self._send_json_bytes({"error": "Not Found"}, status=404)
            return
        if not self._check_protocol_version_header():
            return
        session_id = self.headers.get("Mcp-Session-Id")
        if not session_id:
            self._send_json_bytes(
                {"error": "Missing required Mcp-Session-Id header."},
                status=400,
            )
            return
        if not self.server.mcp_server.sessions.delete(session_id):
            self._send_json_bytes(
                {"error": "Unknown or already terminated MCP session."},
                status=404,
            )
            return
        self._send_json_bytes(
            {"status": "terminated", "session_id": session_id},
            status=200,
        )

    def do_POST(self) -> None:
        if not self._check_origin():
            return
        path = urllib.parse.urlparse(self.path).path
        if path != "/mcp":
            self._send_json_bytes({"error": "Not Found"}, status=404)
            return

        if not self._check_protocol_version_header():
            return

        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            self._send_json_bytes(
                {"error": "Content-Type must be 'application/json'."},
                status=415,
            )
            return

        response_media_type = _select_response_content_type(self.headers.get("Accept"))
        if response_media_type is None:
            self._send_json_bytes(
                {
                    "error": (
                        "Not Acceptable: client must accept 'application/json' "
                        "or 'text/event-stream'."
                    )
                },
                status=406,
            )
            return

        body_bytes, body_err = self._read_request_body()
        if body_err is not None or body_bytes is None:
            status_code, err_msg = body_err or (400, "Failed to read request body.")
            self._send_json_bytes(
                _jsonrpc_error(None, -32700, err_msg),
                status=status_code,
            )
            return

        try:
            payload = json.loads(body_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json_bytes(
                _jsonrpc_error(None, -32700, f"Parse error: {exc}"),
                status=400,
            )
            return

        self._dispatch_mcp_payload(payload, response_media_type)

    def _dispatch_mcp_payload(self, payload: Any, response_media_type: str) -> None:
        """Enforce MCP Streamable HTTP session semantics and execute JSON-RPC."""
        mcp_server = self.server.mcp_server
        incoming_session_id = self.headers.get("Mcp-Session-Id")

        if isinstance(payload, list):
            if not payload:
                self._send_json_bytes(
                    _jsonrpc_error(None, -32600, "Invalid Request: empty JSON-RPC batch."),
                    status=400,
                )
                return
            if any(isinstance(item, dict) and item.get("method") == "initialize" for item in payload):
                self._send_json_bytes(
                    _jsonrpc_error(
                        None,
                        -32600,
                        "Invalid Request: 'initialize' must be sent as a single request, not in a batch.",
                    ),
                    status=400,
                )
                return
            session = self._require_session(incoming_session_id)
            if session is None:
                return
            responses: List[Dict[str, Any]] = []
            for item in payload:
                resp, _, _ = mcp_server.handle_request(item, session_id=incoming_session_id)
                if resp is not None:
                    responses.append(resp)
            extra_headers = {
                "Mcp-Session-Id": incoming_session_id or "",
                "MCP-Protocol-Version": session["protocol_version"],
            }
            if not responses:
                self._send_empty(202, extra_headers=extra_headers)
                return
            self._send_rpc_response(responses, response_media_type, extra_headers)
            return

        if not isinstance(payload, dict):
            self._send_json_bytes(
                _jsonrpc_error(None, -32600, "Invalid Request: expected JSON object or batch array."),
                status=400,
            )
            return

        is_initialize = payload.get("method") == "initialize" and "id" in payload
        if is_initialize:
            resp, new_session_id, negotiated_version = mcp_server.handle_request(payload)
            extra_headers: Dict[str, str] = {}
            if new_session_id:
                extra_headers["Mcp-Session-Id"] = new_session_id
            if negotiated_version:
                extra_headers["MCP-Protocol-Version"] = negotiated_version
            self._send_rpc_response(resp, response_media_type, extra_headers)
            return

        session = self._require_session(incoming_session_id)
        if session is None:
            return

        resp, _, _ = mcp_server.handle_request(payload, session_id=incoming_session_id)
        extra_headers = {
            "Mcp-Session-Id": incoming_session_id or "",
            "MCP-Protocol-Version": session["protocol_version"],
        }
        if resp is None:
            self._send_empty(202, extra_headers=extra_headers)
            return
        self._send_rpc_response(resp, response_media_type, extra_headers)

    def _require_session(self, session_id: Optional[str]) -> Optional[Dict[str, Any]]:
        """Validate Mcp-Session-Id header and emit 400/404 when invalid."""
        if not session_id:
            self._send_json_bytes(
                {
                    "error": (
                        "Missing required Mcp-Session-Id header. "
                        "Send an 'initialize' request to /mcp first."
                    )
                },
                status=400,
            )
            return None
        session = self.server.mcp_server.sessions.get(session_id)
        if session is None:
            self._send_json_bytes(
                {"error": "Unknown or terminated MCP session."},
                status=404,
            )
            return None
        return session

    def _send_rpc_response(
        self,
        payload: Any,
        response_media_type: str,
        extra_headers: Dict[str, str],
    ) -> None:
        if response_media_type == "text/event-stream":
            self._send_sse_json(payload, extra_headers=extra_headers)
        else:
            self._send_json_bytes(payload, status=200, extra_headers=extra_headers)


def create_http_server(
    provider: Optional[GcloudProvider] = None,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    allowed_origins: Optional[Iterable[str]] = None,
) -> GcloudHttpServer:
    """Create a bound GcloudHttpServer without starting the serve loop."""
    mcp_server = GcloudMcpServer(provider=provider)
    return GcloudHttpServer((host, port), mcp_server, allowed_origins=allowed_origins)


def parse_allowed_origins(raw_values: Optional[List[str]]) -> List[str]:
    """Parse repeated/comma-separated --allowed-origins values."""
    origins: List[str] = []
    env_origins = os.environ.get("MCP_GCLOUD_ALLOWED_ORIGINS", "")
    if env_origins:
        origins.extend(item.strip() for item in env_origins.split(",") if item.strip())
    if raw_values:
        for entry in raw_values:
            origins.extend(item.strip() for item in entry.split(",") if item.strip())
    return origins


def build_arg_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for the gcloud Streamable HTTP MCP server."""
    default_port_raw = os.environ.get("PORT", str(DEFAULT_PORT))
    try:
        default_port = int(default_port_raw)
    except ValueError as exc:
        raise ValueError(f"Invalid PORT environment variable: {default_port_raw!r}") from exc

    parser = argparse.ArgumentParser(
        description=(
            "UDMI gcloud MCP Server (Streamable HTTP on /mcp, MCP 2025-03-26)."
        )
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("MCP_GCLOUD_HOST", DEFAULT_HOST),
        help=f"HTTP bind host (default: {DEFAULT_HOST}, or MCP_GCLOUD_HOST).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=default_port,
        help=f"HTTP bind port (default: {DEFAULT_PORT}, or PORT).",
    )
    parser.add_argument(
        "--gcloud-bin",
        default=None,
        help="Explicit path to gcloud executable (default: GCLOUD_BIN or PATH lookup).",
    )
    parser.add_argument(
        "--default-project",
        default=os.environ.get("MCP_GCLOUD_DEFAULT_PROJECT"),
        help="Optional default GCP project ID when not specified per call.",
    )
    parser.add_argument(
        "--gcloud-config-dir",
        default=None,
        help="Optional CLOUDSDK_CONFIG directory path passed to gcloud.",
    )
    parser.add_argument(
        "--working-dir",
        default=None,
        help="Optional working directory for gcloud subprocess execution.",
    )
    parser.add_argument(
        "--default-timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SEC,
        help=f"Default command timeout in seconds (default: {DEFAULT_TIMEOUT_SEC}).",
    )
    parser.add_argument(
        "--max-timeout",
        type=float,
        default=MAX_TIMEOUT_SEC,
        help=f"Maximum allowed per-call timeout in seconds (default: {MAX_TIMEOUT_SEC}).",
    )
    parser.add_argument(
        "--max-output-bytes",
        type=int,
        default=DEFAULT_MAX_OUTPUT_BYTES,
        help=(
            "Maximum captured bytes per stream (stdout/stderr) before truncation "
            f"(default: {DEFAULT_MAX_OUTPUT_BYTES})."
        ),
    )
    parser.add_argument(
        "--allowed-origins",
        action="append",
        default=None,
        help=(
            "Additional allowed HTTP Origin values (comma-separated or repeated; "
            "localhost origins are always permitted). Also reads MCP_GCLOUD_ALLOWED_ORIGINS."
        ),
    )
    return parser


def main(argv: Optional[List[str]] = None) -> None:
    """Entrypoint running the gcloud MCP Streamable HTTP server."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    provider = GcloudProvider(
        gcloud_bin=args.gcloud_bin,
        default_project=args.default_project,
        gcloud_config_dir=args.gcloud_config_dir,
        working_dir=args.working_dir,
        default_timeout_sec=args.default_timeout,
        max_timeout_sec=args.max_timeout,
        max_output_bytes=args.max_output_bytes,
    )
    allowed_origins = parse_allowed_origins(args.allowed_origins)
    httpd = create_http_server(
        provider=provider,
        host=args.host,
        port=args.port,
        allowed_origins=allowed_origins,
    )

    def _handle_signal(_signum: int, _frame: Any) -> None:
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    actual_host, actual_port = httpd.server_address[:2]
    print(
        f"gcloud MCP Streamable HTTP server listening on "
        f"http://{actual_host}:{actual_port}/mcp "
        f"(health: http://{actual_host}:{actual_port}/health, "
        f"gcloud: {provider.gcloud_path})",
        file=sys.stderr,
        flush=True,
    )
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
