"""Unit and live Streamable HTTP integration tests for UDMI gcloud MCP Server."""

import concurrent.futures
import http.client
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from mcp.gcloud.client import GcloudMcpClient
from mcp.gcloud.provider import GcloudProvider
from mcp.gcloud.server import (
    DEFAULT_PROTOCOL_VERSION,
    GcloudMcpServer,
    MCP_TOOLS,
    SERVER_NAME,
    create_http_server,
)


_FAKE_GCLOUD_SCRIPT = """#!{python_exe}
import json
import os
import subprocess
import sys
import time

args = sys.argv[1:]

if args == ["info", "--format=json"] or args[-2:] == ["info", "--format=json"]:
    if os.environ.get("FAKE_GCLOUD_INFO_FAIL") == "1":
        sys.stderr.write("simulated gcloud info error\\n")
        sys.exit(3)
    if os.environ.get("FAKE_GCLOUD_INFO_BAD_JSON") == "1":
        sys.stdout.write("not-json")
        sys.exit(0)
    project = None
    for a in args:
        if a.startswith("--project="):
            project = a.split("=", 1)[1]
    payload = {{
        "basic": {{"version": "999.0.0"}},
        "config": {{
            "account": "tester@example.com",
            "project": project or "ambient-project",
            "active_config_name": "default",
            "universe_domain": "googleapis.com",
            "paths": {{"global_config_dir": os.environ.get("CLOUDSDK_CONFIG", "/tmp/cfg")}},
        }},
        "installation": {{"components": {{"core": "2026.01.01", "beta": "2026.01.01"}}}},
    }}
    sys.stdout.write(json.dumps(payload))
    sys.exit(0)

if "echo-env" in args:
    out = {{
        "argv": args,
        "cwd": os.getcwd(),
        "prompts": os.environ.get("CLOUDSDK_CORE_DISABLE_PROMPTS"),
        "color": os.environ.get("CLOUDSDK_CORE_DISABLE_COLOR"),
        "update_check": os.environ.get("CLOUDSDK_COMPONENT_MANAGER_DISABLE_UPDATE_CHECK"),
        "no_color": os.environ.get("NO_COLOR"),
        "config": os.environ.get("CLOUDSDK_CONFIG"),
    }}
    sys.stdout.write(json.dumps(out))
    sys.exit(0)

if "echo-stdin" in args:
    data = sys.stdin.read()
    sys.stdout.write(data)
    sys.exit(0)

if "fail-cmd" in args:
    sys.stdout.write("partial stdout\\n")
    sys.stderr.write("ERROR: resource not found\\n")
    sys.exit(2)

if "huge-output" in args:
    sys.stdout.write("A" * 50000)
    sys.stderr.write("E" * 50000)
    sys.exit(0)

if "sleep-with-child" in args:
    pid_file = args[args.index("sleep-with-child") + 1]
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)",
        ]
    )
    with open(pid_file, "w", encoding="utf-8") as handle:
        handle.write(str(child.pid))
    time.sleep(30)
    sys.exit(0)

if "sleep-brief" in args:
    time.sleep(0.15)
    sys.stdout.write(json.dumps({{"argv": args}}))
    sys.exit(0)

sys.stdout.write(json.dumps({{"argv": args}}))
sys.exit(0)
"""


def _create_fake_gcloud(directory: str) -> str:
    script_path = os.path.join(directory, "fake_gcloud")
    with open(script_path, "w", encoding="utf-8") as handle:
        handle.write(_FAKE_GCLOUD_SCRIPT.format(python_exe=sys.executable))
    os.chmod(script_path, os.stat(script_path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script_path


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _raw_http_request(
    port: int,
    method: str,
    path: str,
    body: bytes = b"",
    headers: dict = None,
):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        resp_body = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, resp_body
    finally:
        conn.close()


class TestGcloudProvider(unittest.TestCase):
    """Unit tests for GcloudProvider validation, execution, and safeguards."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.fake_gcloud = _create_fake_gcloud(self.tmpdir.name)
        self.config_dir = os.path.join(self.tmpdir.name, "cfg")
        os.makedirs(self.config_dir)
        self.work_dir = os.path.join(self.tmpdir.name, "work")
        os.makedirs(self.work_dir)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_fail_fast_missing_binary_on_path(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GCLOUD_BIN", None)
            with patch("shutil.which", return_value=None):
                with self.assertRaises(FileNotFoundError):
                    GcloudProvider()

    def test_fail_fast_explicit_missing_or_non_executable_bin(self):
        with self.assertRaises(FileNotFoundError):
            GcloudProvider(gcloud_bin=os.path.join(self.tmpdir.name, "missing_gcloud"))

        non_exec = os.path.join(self.tmpdir.name, "not_exec")
        with open(non_exec, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\n")
        os.chmod(non_exec, 0o644)
        with self.assertRaises(FileNotFoundError):
            GcloudProvider(gcloud_bin=non_exec)

    def test_fail_fast_invalid_directories_and_limits(self):
        with self.assertRaises(FileNotFoundError):
            GcloudProvider(gcloud_bin=self.fake_gcloud, gcloud_config_dir="/no/such/dir/xyz")
        with self.assertRaises(FileNotFoundError):
            GcloudProvider(gcloud_bin=self.fake_gcloud, working_dir="/no/such/dir/xyz")
        with self.assertRaises(ValueError):
            GcloudProvider(gcloud_bin=self.fake_gcloud, default_timeout_sec=0)
        with self.assertRaises(ValueError):
            GcloudProvider(gcloud_bin=self.fake_gcloud, default_timeout_sec=10, max_timeout_sec=5)
        with self.assertRaises(ValueError):
            GcloudProvider(gcloud_bin=self.fake_gcloud, max_output_bytes=0)

    def test_argument_validation_and_conflicts(self):
        provider = GcloudProvider(
            gcloud_bin=self.fake_gcloud,
            default_timeout_sec=10.0,
            max_timeout_sec=30.0,
        )

        for bad_args in ([], "projects list", [""], ["   "], [123], ["ok", "bad\x00arg"], ["gcloud", "projects"], ["/usr/bin/gcloud", "info"]):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {bad_args!r}"):
                provider.run_gcloud(bad_args)  # type: ignore[arg-type]

        with self.assertRaises(ValueError):
            provider.run_gcloud(["projects", "list", "--project=a"], project="b")
        with self.assertRaises(ValueError):
            provider.run_gcloud(["projects", "list", "--format", "yaml"], output_format="json")
        with self.assertRaises(ValueError):
            provider.run_gcloud(
                ["projects", "list", "--impersonate-service-account=a@b"],
                impersonate_service_account="c@d",
            )
        with self.assertRaises(ValueError):
            provider.run_gcloud(["projects", "list", "--configuration=one"], configuration="two")
        with self.assertRaises(ValueError):
            provider.run_gcloud(["projects", "list"], timeout_sec=0)
        with self.assertRaises(ValueError):
            provider.run_gcloud(["projects", "list"], timeout_sec=31.0)
        with self.assertRaises(ValueError):
            provider.run_gcloud(["projects", "list"], timeout_sec=True)  # type: ignore[arg-type]

        # Flag after '--' passthrough separator must NOT trigger conflict
        res = provider.run_gcloud(["compute", "ssh", "vm1", "--", "--project=inner"], project="outer")
        self.assertEqual(res["exit_code"], 0)
        parsed = json.loads(res["stdout"])
        self.assertEqual(parsed["argv"], ["--project=outer", "compute", "ssh", "vm1", "--", "--project=inner"])

    def test_shell_injection_immunity(self):
        provider = GcloudProvider(gcloud_bin=self.fake_gcloud)
        dangerous_args = [
            "projects",
            "list",
            "--filter=name; echo PWNED",
            "$(whoami)",
            "`id`",
            "| cat /etc/passwd",
            "$HOME",
        ]
        res = provider.run_gcloud(dangerous_args)
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(json.loads(res["stdout"])["argv"], dangerous_args)

    def test_non_interactive_env_and_default_project(self):
        provider = GcloudProvider(
            gcloud_bin=self.fake_gcloud,
            default_project="srv-default-proj",
            gcloud_config_dir=self.config_dir,
            working_dir=self.work_dir,
        )
        res = provider.run_gcloud(["echo-env"])
        self.assertEqual(res["exit_code"], 0)
        data = json.loads(res["stdout"])
        self.assertEqual(data["argv"], ["--project=srv-default-proj", "echo-env"])
        self.assertEqual(data["cwd"], os.path.realpath(self.work_dir))
        self.assertEqual(data["prompts"], "1")
        self.assertEqual(data["color"], "1")
        self.assertEqual(data["update_check"], "1")
        self.assertEqual(data["no_color"], "1")
        self.assertEqual(data["config"], self.config_dir)

        # Explicit project overrides default_project
        res2 = provider.run_gcloud(["echo-env"], project="override-proj", output_format="json")
        self.assertEqual(
            json.loads(res2["stdout"])["argv"],
            ["--project=override-proj", "--format=json", "echo-env"],
        )

    def test_stdin_forwarding_and_nonzero_exit(self):
        provider = GcloudProvider(gcloud_bin=self.fake_gcloud)
        res = provider.run_gcloud(["echo-stdin"], stdin="secret-payload\nline2")
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["stdout"], "secret-payload\nline2")

        err_res = provider.run_gcloud(["fail-cmd"])
        self.assertEqual(err_res["exit_code"], 2)
        self.assertFalse(err_res["timed_out"])
        self.assertIn("partial stdout", err_res["stdout"])
        self.assertIn("ERROR: resource not found", err_res["stderr"])

    def test_output_truncation_without_deadlock(self):
        provider = GcloudProvider(gcloud_bin=self.fake_gcloud, max_output_bytes=1024)
        res = provider.run_gcloud(["huge-output"])
        self.assertEqual(res["exit_code"], 0)
        self.assertTrue(res["stdout_truncated"])
        self.assertTrue(res["stderr_truncated"])
        self.assertEqual(len(res["stdout"]), 1024)
        self.assertEqual(len(res["stderr"]), 1024)

    def test_timeout_terminates_process_group(self):
        provider = GcloudProvider(gcloud_bin=self.fake_gcloud)
        pid_file = os.path.join(self.tmpdir.name, "child.pid")
        res = provider.run_gcloud(["sleep-with-child", pid_file], timeout_sec=0.4)
        self.assertTrue(res["timed_out"])
        self.assertIsNone(res["exit_code"])

        if os.path.exists(pid_file):
            with open(pid_file, "r", encoding="utf-8") as handle:
                child_pid = int(handle.read().strip())
            # Verify grandchild is no longer running (gone or zombie awaiting init reap)
            running = True
            for _ in range(20):
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    running = False
                    break
                status_path = f"/proc/{child_pid}/status"
                if os.path.exists(status_path):
                    with open(status_path, "r", encoding="utf-8") as handle:
                        status_txt = handle.read()
                    if "State:\tZ" in status_txt:
                        running = False
                        break
                time.sleep(0.05)
            self.assertFalse(running, f"Grandchild process {child_pid} still running after timeout")

    def test_gcloud_status_and_health(self):
        provider = GcloudProvider(
            gcloud_bin=self.fake_gcloud,
            default_project="my-proj",
            gcloud_config_dir=self.config_dir,
        )
        h = provider.health()
        self.assertEqual(h["status"], "UP")
        self.assertEqual(h["service"], SERVER_NAME)
        self.assertEqual(h["gcloud_path"], self.fake_gcloud)

        status = provider.gcloud_status()
        self.assertEqual(status["sdk_version"], "999.0.0")
        self.assertEqual(status["active_account"], "tester@example.com")
        self.assertEqual(status["active_project"], "my-proj")
        self.assertEqual(status["active_configuration"], "default")
        self.assertEqual(status["config_dir"], self.config_dir)
        self.assertEqual(status["components"]["core"], "2026.01.01")

        with patch.dict(os.environ, {"FAKE_GCLOUD_INFO_FAIL": "1"}):
            with self.assertRaises(RuntimeError):
                provider.gcloud_status()
        with patch.dict(os.environ, {"FAKE_GCLOUD_INFO_BAD_JSON": "1"}):
            with self.assertRaises(RuntimeError):
                provider.gcloud_status()


class TestGcloudStreamableHttpServer(unittest.TestCase):
    """Protocol & transport tests for MCP 2025-03-26 Streamable HTTP on /mcp."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.fake_gcloud = _create_fake_gcloud(cls.tmpdir.name)
        cls.provider = GcloudProvider(gcloud_bin=cls.fake_gcloud, default_timeout_sec=10.0)
        cls.httpd = create_http_server(
            provider=cls.provider,
            host="127.0.0.1",
            port=0,
            allowed_origins=["https://trusted.example"],
        )
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmpdir.cleanup()

    def _init_session(self, protocol_version: str = DEFAULT_PROTOCOL_VERSION) -> str:
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": protocol_version,
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "1.0"},
            },
        }).encode("utf-8")
        status, hdrs, raw = _raw_http_request(
            self.port,
            "POST",
            "/mcp",
            body=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )
        self.assertEqual(status, 200)
        sid = hdrs.get("mcp-session-id")
        self.assertTrue(sid)
        resp = json.loads(raw.decode("utf-8"))
        self.assertEqual(resp["result"]["serverInfo"]["name"], SERVER_NAME)
        return sid

    def test_health_and_canonical_paths(self):
        status, _, raw = _raw_http_request(self.port, "GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw.decode("utf-8"))["status"], "UP")

        status_head, _, raw_head = _raw_http_request(self.port, "HEAD", "/health")
        self.assertEqual(status_head, 200)
        self.assertEqual(raw_head, b"")

        # Non-canonical paths must return 404 (no legacy /rpc or /sse aliases)
        for method, path in (("POST", "/"), ("POST", "/rpc"), ("GET", "/sse"), ("POST", "/message"), ("GET", "/other")):
            st, _, _ = _raw_http_request(
                self.port,
                method,
                path,
                body=b"{}" if method == "POST" else b"",
                headers={"Content-Type": "application/json"} if method == "POST" else {},
            )
            self.assertEqual(st, 404, f"Expected 404 for {method} {path}")

    def test_session_lifecycle_and_delete(self):
        # Request without Mcp-Session-Id -> 400
        list_body = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode("utf-8")
        status, _, _ = _raw_http_request(
            self.port,
            "POST",
            "/mcp",
            body=list_body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        self.assertEqual(status, 400)

        # Unknown session -> 404
        status, _, _ = _raw_http_request(
            self.port,
            "POST",
            "/mcp",
            body=list_body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Mcp-Session-Id": "nonexistent-session",
            },
        )
        self.assertEqual(status, 404)

        # Initialize -> returns Mcp-Session-Id
        sid = self._init_session()

        # notifications/initialized -> 202 Accepted with empty body
        notif = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode("utf-8")
        status, hdrs, raw = _raw_http_request(
            self.port,
            "POST",
            "/mcp",
            body=notif,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Mcp-Session-Id": sid,
                "MCP-Protocol-Version": DEFAULT_PROTOCOL_VERSION,
            },
        )
        self.assertEqual(status, 202)
        self.assertEqual(raw, b"")
        self.assertEqual(hdrs.get("mcp-session-id"), sid)

        # GET /mcp -> 405 Method Not Allowed per MCP 2025-03-26
        status, hdrs, _ = _raw_http_request(
            self.port,
            "GET",
            "/mcp",
            headers={"Mcp-Session-Id": sid},
        )
        self.assertEqual(status, 405)
        self.assertIn("POST", hdrs.get("allow", ""))

        # DELETE /mcp without header -> 400
        status, _, _ = _raw_http_request(self.port, "DELETE", "/mcp")
        self.assertEqual(status, 400)

        # DELETE /mcp terminates session -> subsequent call gets 404
        status, _, _ = _raw_http_request(
            self.port, "DELETE", "/mcp", headers={"Mcp-Session-Id": sid}
        )
        self.assertEqual(status, 200)

        status, _, _ = _raw_http_request(
            self.port,
            "POST",
            "/mcp",
            body=list_body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Mcp-Session-Id": sid,
            },
        )
        self.assertEqual(status, 404)

    def test_protocol_version_negotiation_and_header_validation(self):
        # 2024-11-05 accepted and matched
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        }).encode("utf-8")
        status, hdrs, raw = _raw_http_request(
            self.port,
            "POST",
            "/mcp",
            body=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("mcp-protocol-version"), "2024-11-05")
        self.assertEqual(json.loads(raw.decode("utf-8"))["result"]["protocolVersion"], "2024-11-05")

        # Unknown requested version falls back to server's canonical 2025-03-26
        body_old = json.dumps({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "initialize",
            "params": {"protocolVersion": "1999-01-01"},
        }).encode("utf-8")
        status, hdrs, raw = _raw_http_request(
            self.port,
            "POST",
            "/mcp",
            body=body_old,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("mcp-protocol-version"), DEFAULT_PROTOCOL_VERSION)

        # Unsupported MCP-Protocol-Version HTTP header -> 400
        status, _, _ = _raw_http_request(
            self.port,
            "POST",
            "/mcp",
            body=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "MCP-Protocol-Version": "1999-01-01",
            },
        )
        self.assertEqual(status, 400)

    def test_origin_dns_rebinding_protection(self):
        # Untrusted origin rejected with 403
        status, _, _ = _raw_http_request(
            self.port,
            "GET",
            "/health",
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(status, 403)

        # Localhost origin permitted
        status, hdrs, _ = _raw_http_request(
            self.port,
            "OPTIONS",
            "/mcp",
            headers={"Origin": "http://localhost:5173"},
        )
        self.assertEqual(status, 204)
        self.assertEqual(hdrs.get("access-control-allow-origin"), "http://localhost:5173")

        # Explicitly allowlisted origin permitted
        status, hdrs, _ = _raw_http_request(
            self.port,
            "OPTIONS",
            "/mcp",
            headers={"Origin": "https://trusted.example"},
        )
        self.assertEqual(status, 204)
        self.assertEqual(hdrs.get("access-control-allow-origin"), "https://trusted.example")

    def test_content_type_accept_sse_and_batch(self):
        sid = self._init_session()

        # Bad Content-Type -> 415
        status, _, _ = _raw_http_request(
            self.port,
            "POST",
            "/mcp",
            body=b"{}",
            headers={"Content-Type": "text/plain", "Mcp-Session-Id": sid},
        )
        self.assertEqual(status, 415)

        # Bad Accept -> 406
        status, _, _ = _raw_http_request(
            self.port,
            "POST",
            "/mcp",
            body=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
            headers={
                "Content-Type": "application/json",
                "Accept": "text/plain",
                "Mcp-Session-Id": sid,
            },
        )
        self.assertEqual(status, 406)

        # SSE-only Accept -> text/event-stream frame
        status, hdrs, raw = _raw_http_request(
            self.port,
            "POST",
            "/mcp",
            body=b'{"jsonrpc":"2.0","id":9,"method":"ping"}',
            headers={
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "Mcp-Session-Id": sid,
            },
        )
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", hdrs.get("content-type", ""))
        text = raw.decode("utf-8")
        self.assertTrue(text.startswith("event: message\ndata: "))
        data_line = [ln for ln in text.splitlines() if ln.startswith("data: ")][0]
        self.assertEqual(json.loads(data_line[6:])["id"], 9)

        # Empty batch -> 400
        status, _, _ = _raw_http_request(
            self.port,
            "POST",
            "/mcp",
            body=b"[]",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Mcp-Session-Id": sid,
            },
        )
        self.assertEqual(status, 400)

        # Valid batch [ping, tools/list]
        batch = json.dumps([
            {"jsonrpc": "2.0", "id": 10, "method": "ping"},
            {"jsonrpc": "2.0", "id": 11, "method": "tools/list"},
        ]).encode("utf-8")
        status, _, raw = _raw_http_request(
            self.port,
            "POST",
            "/mcp",
            body=batch,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Mcp-Session-Id": sid,
            },
        )
        self.assertEqual(status, 200)
        batch_resp = json.loads(raw.decode("utf-8"))
        self.assertEqual(len(batch_resp), 2)
        self.assertEqual([r["id"] for r in batch_resp], [10, 11])

        # Notification-only batch -> 202 Accepted
        notif_batch = json.dumps([
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        ]).encode("utf-8")
        status, _, raw = _raw_http_request(
            self.port,
            "POST",
            "/mcp",
            body=notif_batch,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Mcp-Session-Id": sid,
            },
        )
        self.assertEqual(status, 202)
        self.assertEqual(raw, b"")

    def test_chunked_transfer_encoding(self):
        sid = self._init_session()
        payload = json.dumps({"jsonrpc": "2.0", "id": 42, "method": "ping"}).encode("utf-8")
        chunked_body = f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n0\r\n\r\n"

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest("POST", "/mcp")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Accept", "application/json")
            conn.putheader("Transfer-Encoding", "chunked")
            conn.putheader("Mcp-Session-Id", sid)
            conn.endheaders()
            conn.send(chunked_body)
            resp = conn.getresponse()
            raw = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertEqual(json.loads(raw.decode("utf-8"))["id"], 42)
        finally:
            conn.close()

    def test_tool_calls_errors_and_strict_method_routing(self):
        sid = self._init_session()
        hdrs = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Mcp-Session-Id": sid,
        }

        # Direct non-MCP method routing MUST fail with -32601
        status, _, raw = _raw_http_request(
            self.port,
            "POST",
            "/mcp",
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "run_gcloud", "params": {"args": ["version"]}}).encode("utf-8"),
            headers=hdrs,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw.decode("utf-8"))["error"]["code"], -32601)

        # Unexpected parameter rejected with -32602
        status, _, raw = _raw_http_request(
            self.port,
            "POST",
            "/mcp",
            body=json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "run_gcloud", "arguments": {"args": ["version"], "bogus": 1}},
            }).encode("utf-8"),
            headers=hdrs,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw.decode("utf-8"))["error"]["code"], -32602)

        # Non-zero exit sets MCP isError=True while preserving structured output
        status, _, raw = _raw_http_request(
            self.port,
            "POST",
            "/mcp",
            body=json.dumps({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "run_gcloud", "arguments": {"args": ["fail-cmd"]}},
            }).encode("utf-8"),
            headers=hdrs,
        )
        self.assertEqual(status, 200)
        tool_res = json.loads(raw.decode("utf-8"))["result"]
        self.assertTrue(tool_res["isError"])
        inner = json.loads(tool_res["content"][0]["text"])
        self.assertEqual(inner["exit_code"], 2)
        self.assertIn("resource not found", inner["stderr"])

    def test_concurrent_requests(self):
        with GcloudMcpClient(f"http://127.0.0.1:{self.port}/mcp") as client:
            start = time.monotonic()
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                futs = [
                    pool.submit(client.run_gcloud, ["sleep-brief", str(i)])
                    for i in range(4)
                ]
                results = [f.result() for f in futs]
            elapsed = time.monotonic() - start
            self.assertEqual(len(results), 4)
            for idx, res in enumerate(results):
                self.assertEqual(res["exit_code"], 0)
                self.assertEqual(json.loads(res["stdout"])["argv"], ["sleep-brief", str(idx)])
            # 4 x 0.15s sequentially would take >= 0.6s; concurrent execution finishes much faster
            self.assertLess(elapsed, 0.55)


class TestGcloudMcpClientAndLiveRunner(unittest.TestCase):
    """End-to-end tests for GcloudMcpClient and live bin/mcp_gcloud execution."""

    def test_client_rejects_non_canonical_endpoints(self):
        with self.assertRaises(ValueError):
            GcloudMcpClient("http://127.0.0.1:8089/rpc")
        with self.assertRaises(ValueError):
            GcloudMcpClient("127.0.0.1:8089/mcp")

    def test_client_full_session_with_stub(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_gcloud = _create_fake_gcloud(tmpdir)
            provider = GcloudProvider(gcloud_bin=fake_gcloud, default_project="client-proj")
            httpd = create_http_server(provider=provider, host="127.0.0.1", port=0)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                endpoint = f"http://127.0.0.1:{port}/mcp"
                with GcloudMcpClient(endpoint, headers={"X-Custom-Proxy": "iap-test"}) as client:
                    self.assertIsNotNone(client.session_id)
                    saved_sid = client.session_id

                    self.assertEqual(client.health()["status"], "UP")
                    self.assertEqual(client.ping(), {})

                    tools = [t["name"] for t in client.tools_list()]
                    self.assertEqual(tools, [t["name"] for t in MCP_TOOLS])

                    st = client.gcloud_status()
                    self.assertEqual(st["sdk_version"], "999.0.0")
                    self.assertEqual(st["active_project"], "client-proj")

                    res = client.run_gcloud(["echo-stdin"], stdin="hello-remote")
                    self.assertEqual(res["exit_code"], 0)
                    self.assertEqual(res["stdout"], "hello-remote")

                # Verify context manager closed session on server
                status, _, _ = _raw_http_request(
                    port,
                    "POST",
                    "/mcp",
                    body=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "Mcp-Session-Id": saved_sid or "",
                    },
                )
                self.assertEqual(status, 404)
            finally:
                httpd.shutdown()
                httpd.server_close()

    @unittest.skipIf(shutil.which("gcloud") is None, "host gcloud binary not installed")
    def test_live_bin_mcp_gcloud_with_real_gcloud(self):
        port = _find_free_port()
        with tempfile.TemporaryDirectory() as cfg_dir:
            proc = subprocess.Popen(
                [
                    "bin/mcp_gcloud",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--gcloud-config-dir",
                    cfg_dir,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                endpoint = f"http://127.0.0.1:{port}/mcp"
                client = GcloudMcpClient(endpoint, timeout=30.0)
                ready = False
                for _ in range(50):
                    if proc.poll() is not None:
                        break
                    try:
                        if client.health().get("status") == "UP":
                            ready = True
                            break
                    except Exception:
                        time.sleep(0.1)
                self.assertTrue(
                    ready,
                    f"bin/mcp_gcloud failed to become healthy (rc={proc.poll()}): "
                    f"{proc.stderr.read() if proc.poll() is not None else 'timed out'}",
                )

                with client:
                    status = client.gcloud_status(timeout_sec=20.0)
                    self.assertTrue(status["sdk_version"])
                    self.assertEqual(status["config_dir"], os.path.realpath(cfg_dir))

                    ver = client.run_gcloud(["version"], output_format="json", timeout_sec=20.0)
                    self.assertEqual(ver["exit_code"], 0)
                    ver_json = json.loads(ver["stdout"])
                    self.assertIn("Google Cloud SDK", ver_json)

                    bad = client.run_gcloud(["--definitely-not-a-valid-gcloud-flag"], timeout_sec=20.0)
                    self.assertNotEqual(bad["exit_code"], 0)
                    self.assertTrue(bad["stderr"].strip())

                proc.send_signal(signal.SIGTERM)
                exit_code = proc.wait(timeout=5)
                self.assertEqual(exit_code, 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
