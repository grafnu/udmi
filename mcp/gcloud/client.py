"""Streamable HTTP (MCP 2025-03-26) client for the UDMI gcloud MCP server."""

import itertools
import json
from typing import Any, Dict, List, Optional
import urllib.error
import urllib.parse
import urllib.request


DEFAULT_ENDPOINT = "http://127.0.0.1:8089/mcp"
PROTOCOL_VERSION = "2025-03-26"


def _parse_sse_json(raw_body: str) -> Any:
    """Extract the first JSON-RPC payload from an SSE response stream."""
    data_lines: List[str] = []
    for line in raw_body.splitlines():
        if line.startswith("data:"):
            data_lines.append(line[len("data:"):].lstrip())
        elif not line.strip() and data_lines:
            break
    if not data_lines:
        raise RuntimeError(f"Empty SSE response from MCP server: {raw_body!r}")
    return json.loads("\n".join(data_lines))


class GcloudMcpClient:
    """MCP 2025-03-26 Streamable HTTP client for remote gcloud execution."""

    def __init__(
        self,
        endpoint: str = DEFAULT_ENDPOINT,
        timeout: float = 65.0,
        headers: Optional[Dict[str, str]] = None,
    ):
        parsed = urllib.parse.urlsplit(endpoint)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(
                f"Invalid MCP endpoint URL '{endpoint}': expected http(s)://<host>[:port]/mcp"
            )
        if parsed.path != "/mcp":
            raise ValueError(
                f"Non-canonical MCP endpoint path '{parsed.path}': expected '/mcp' "
                f"(e.g. '{parsed.scheme}://{parsed.netloc}/mcp')."
            )
        self.endpoint = endpoint
        self.health_endpoint = urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, "/health", "", "")
        )
        self.timeout = float(timeout)
        self.extra_headers = dict(headers or {})
        self.session_id: Optional[str] = None
        self.protocol_version: str = PROTOCOL_VERSION
        self._id_counter = itertools.count(1)
        if parsed.hostname in ("127.0.0.1", "localhost", "::1"):
            self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        else:
            self._opener = urllib.request.build_opener()

    def __enter__(self) -> "GcloudMcpClient":
        self.initialize()
        return self

    def __exit__(self, _exc_type: Any, _exc_val: Any, _exc_tb: Any) -> None:
        self.close()

    def _base_headers(self, include_session: bool = True) -> Dict[str, str]:
        hdrs = dict(self.extra_headers)
        hdrs["Content-Type"] = "application/json"
        hdrs["Accept"] = "application/json, text/event-stream"
        hdrs["MCP-Protocol-Version"] = self.protocol_version
        if include_session and self.session_id:
            hdrs["Mcp-Session-Id"] = self.session_id
        return hdrs

    def _post_jsonrpc(
        self,
        payload: Dict[str, Any],
        timeout: Optional[float] = None,
        include_session: bool = True,
    ) -> Any:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.endpoint,
            data=data,
            headers=self._base_headers(include_session=include_session),
            method="POST",
        )
        effective_timeout = self.timeout if timeout is None else max(self.timeout, float(timeout))
        try:
            with self._opener.open(req, timeout=effective_timeout) as resp:
                status = resp.status
                new_sid = resp.headers.get("Mcp-Session-Id")
                if new_sid:
                    self.session_id = new_sid
                content_type = (resp.headers.get("Content-Type") or "").lower()
                raw_body = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"MCP HTTP error ({exc.code}) from {self.endpoint}: {body}"
            ) from exc
        except Exception as exc:
            raise RuntimeError(
                f"Failed to connect to gcloud MCP server at {self.endpoint}: {exc}"
            ) from exc

        if status == 202 or not raw_body.strip():
            return None

        if "text/event-stream" in content_type:
            resp_data = _parse_sse_json(raw_body)
        else:
            resp_data = json.loads(raw_body)

        if isinstance(resp_data, dict) and "error" in resp_data:
            err = resp_data["error"]
            code = err.get("code", -1) if isinstance(err, dict) else -1
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise RuntimeError(f"MCP JSON-RPC error [{code}]: {msg}")

        return resp_data.get("result") if isinstance(resp_data, dict) else resp_data

    def initialize(
        self,
        client_name: str = "udmi-gcloud-client",
        client_version: str = "1.0.0",
    ) -> Dict[str, Any]:
        """Perform MCP initialize handshake and send notifications/initialized."""
        req = {
            "jsonrpc": "2.0",
            "id": next(self._id_counter),
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": client_name, "version": client_version},
            },
        }
        result = self._post_jsonrpc(req, include_session=False)
        if not self.session_id:
            raise RuntimeError(
                "MCP server did not return required Mcp-Session-Id header on initialize."
            )
        if isinstance(result, dict) and isinstance(result.get("protocolVersion"), str):
            self.protocol_version = result["protocolVersion"]

        self._post_jsonrpc(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            include_session=True,
        )
        return result

    def _ensure_initialized(self) -> None:
        if not self.session_id:
            self.initialize()

    def close(self) -> None:
        """Terminate the active MCP session via DELETE /mcp."""
        if not self.session_id:
            return
        headers = dict(self.extra_headers)
        headers["Mcp-Session-Id"] = self.session_id
        headers["MCP-Protocol-Version"] = self.protocol_version
        req = urllib.request.Request(
            self.endpoint,
            headers=headers,
            method="DELETE",
        )
        try:
            with self._opener.open(req, timeout=self.timeout):
                pass
        finally:
            self.session_id = None

    def health(self) -> Dict[str, Any]:
        """Query GET /health on the server."""
        req = urllib.request.Request(
            self.health_endpoint,
            headers=dict(self.extra_headers),
            method="GET",
        )
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"Health check HTTP error ({exc.code}) at {self.health_endpoint}: {body}"
            ) from exc

    def ping(self) -> Dict[str, Any]:
        """Send an MCP ping request within the active session."""
        self._ensure_initialized()
        return self._post_jsonrpc(
            {"jsonrpc": "2.0", "id": next(self._id_counter), "method": "ping", "params": {}}
        )

    def tools_list(self) -> List[Dict[str, Any]]:
        """Return the server's registered MCP tool definitions."""
        self._ensure_initialized()
        res = self._post_jsonrpc(
            {"jsonrpc": "2.0", "id": next(self._id_counter), "method": "tools/list", "params": {}}
        )
        return res.get("tools", []) if isinstance(res, dict) else []

    def call_tool(
        self,
        name: str,
        arguments: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Invoke an MCP tool and return parsed content plus isError metadata."""
        self._ensure_initialized()
        res = self._post_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": next(self._id_counter),
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments or {}},
            },
            timeout=timeout,
        )
        is_error = bool(res.get("isError", False)) if isinstance(res, dict) else False
        content_items = res.get("content", []) if isinstance(res, dict) else []
        parsed: Any = res
        if content_items and isinstance(content_items[0], dict):
            text = content_items[0].get("text", "")
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                parsed = text
        return {"result": parsed, "isError": is_error, "raw": res}

    def gcloud_status(self, timeout_sec: Optional[float] = None) -> Dict[str, Any]:
        """Inspect the remote server's gcloud SDK version, active config, and account."""
        args: Dict[str, Any] = {}
        if timeout_sec is not None:
            args["timeout_sec"] = timeout_sec
        call_res = self.call_tool(
            "gcloud_status",
            arguments=args,
            timeout=(timeout_sec + 5.0) if timeout_sec is not None else None,
        )
        if call_res["isError"]:
            raise RuntimeError(f"gcloud_status failed: {call_res['result']}")
        return call_res["result"]

    def run_gcloud(
        self,
        args: List[str],
        project: Optional[str] = None,
        output_format: Optional[str] = None,
        impersonate_service_account: Optional[str] = None,
        configuration: Optional[str] = None,
        stdin: Optional[str] = None,
        timeout_sec: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Execute a gcloud command on the remote MCP server."""
        tool_args: Dict[str, Any] = {"args": args}
        if project is not None:
            tool_args["project"] = project
        if output_format is not None:
            tool_args["format"] = output_format
        if impersonate_service_account is not None:
            tool_args["impersonate_service_account"] = impersonate_service_account
        if configuration is not None:
            tool_args["configuration"] = configuration
        if stdin is not None:
            tool_args["stdin"] = stdin
        if timeout_sec is not None:
            tool_args["timeout_sec"] = timeout_sec

        call_res = self.call_tool(
            "run_gcloud",
            arguments=tool_args,
            timeout=(timeout_sec + 5.0) if timeout_sec is not None else None,
        )
        if isinstance(call_res["result"], dict):
            return call_res["result"]
        raise RuntimeError(f"run_gcloud failed: {call_res['result']}")
