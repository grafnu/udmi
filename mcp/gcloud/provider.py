"""Provider executing host-installed gcloud CLI commands safely for MCP."""

import json
import os
import shutil
import signal
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_TIMEOUT_SEC = 60.0
MAX_TIMEOUT_SEC = 600.0
DEFAULT_MAX_OUTPUT_BYTES = 1024 * 1024  # 1 MiB per stream
_STREAM_READ_CHUNK_BYTES = 65536


def _has_flag(args: List[str], flag: str) -> bool:
    """Return True if flag appears before any '--' end-of-options marker."""
    flag_prefix = f"{flag}="
    for arg in args:
        if arg == "--":
            return False
        if arg == flag or arg.startswith(flag_prefix):
            return True
    return False


def _validate_optional_str(name: str, value: Any) -> Optional[str]:
    """Validate an optional non-empty string argument without NUL bytes."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"'{name}' must be a string.")
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"'{name}' must be a non-empty string when provided.")
    if "\x00" in stripped:
        raise ValueError(f"'{name}' must not contain NUL characters.")
    return stripped


def _read_bounded_stream(
    stream: Any,
    max_bytes: int,
    result_slot: List[Tuple[bytes, bool]],
) -> None:
    """Drain stream into bounded bytearray without deadlocking the child."""
    buf = bytearray()
    truncated = False
    try:
        while True:
            chunk = stream.read(_STREAM_READ_CHUNK_BYTES)
            if not chunk:
                break
            remaining = max_bytes - len(buf)
            if remaining > 0:
                if len(chunk) <= remaining:
                    buf.extend(chunk)
                else:
                    buf.extend(chunk[:remaining])
                    truncated = True
            else:
                truncated = True
    finally:
        try:
            stream.close()
        except OSError:
            pass
        result_slot.append((bytes(buf), truncated))


def _write_stdin_payload(stream: Any, payload: bytes) -> None:
    """Write UTF-8 stdin payload to subprocess and close pipe."""
    try:
        stream.write(payload)
        stream.flush()
    except (BrokenPipeError, OSError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


class GcloudProvider:
    """Wraps the host-installed gcloud binary with non-interactive safeguards."""

    def __init__(
        self,
        gcloud_bin: Optional[str] = None,
        default_project: Optional[str] = None,
        gcloud_config_dir: Optional[str] = None,
        working_dir: Optional[str] = None,
        default_timeout_sec: float = DEFAULT_TIMEOUT_SEC,
        max_timeout_sec: float = MAX_TIMEOUT_SEC,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    ):
        self.gcloud_path = self._resolve_gcloud_bin(gcloud_bin)
        self.default_project = _validate_optional_str("default_project", default_project)
        self.gcloud_config_dir = self._validate_directory(
            "gcloud_config_dir", gcloud_config_dir
        )
        self.working_dir = self._validate_directory("working_dir", working_dir)

        if isinstance(default_timeout_sec, bool) or default_timeout_sec <= 0:
            raise ValueError("default_timeout_sec must be a positive number.")
        if isinstance(max_timeout_sec, bool) or max_timeout_sec < default_timeout_sec:
            raise ValueError(
                "max_timeout_sec must be greater than or equal to default_timeout_sec."
            )
        if isinstance(max_output_bytes, bool) or not isinstance(max_output_bytes, int) or max_output_bytes <= 0:
            raise ValueError("max_output_bytes must be a positive integer.")

        self.default_timeout_sec = float(default_timeout_sec)
        self.max_timeout_sec = float(max_timeout_sec)
        self.max_output_bytes = max_output_bytes

    @staticmethod
    def _resolve_gcloud_bin(gcloud_bin: Optional[str]) -> str:
        """Resolve and verify the gcloud executable, failing fast if absent."""
        configured = gcloud_bin if gcloud_bin is not None else os.environ.get("GCLOUD_BIN")
        if configured is not None:
            configured = configured.strip()
            if not configured:
                raise ValueError("gcloud_bin must not be empty when specified.")
            expanded = os.path.abspath(os.path.expanduser(configured))
            if not os.path.isfile(expanded) or not os.access(expanded, os.X_OK):
                raise FileNotFoundError(
                    f"Configured gcloud binary is not an executable file: {expanded}"
                )
            return expanded

        found = shutil.which("gcloud")
        if not found:
            raise FileNotFoundError(
                "gcloud executable not found on PATH. Install Google Cloud CLI "
                "or specify --gcloud-bin."
            )
        return os.path.abspath(found)

    @staticmethod
    def _validate_directory(name: str, path: Optional[str]) -> Optional[str]:
        """Validate an optional directory path exists."""
        if path is None:
            return None
        expanded = os.path.abspath(os.path.expanduser(path))
        if not os.path.isdir(expanded):
            raise FileNotFoundError(f"Configured {name} does not exist or is not a directory: {expanded}")
        return expanded

    def _build_env(self) -> Dict[str, str]:
        """Build subprocess environment with ambient creds and non-interactive defaults."""
        env = os.environ.copy()
        env["CLOUDSDK_CORE_DISABLE_PROMPTS"] = "1"
        env["CLOUDSDK_CORE_DISABLE_COLOR"] = "1"
        env["CLOUDSDK_COMPONENT_MANAGER_DISABLE_UPDATE_CHECK"] = "1"
        env["NO_COLOR"] = "1"
        if self.gcloud_config_dir is not None:
            env["CLOUDSDK_CONFIG"] = self.gcloud_config_dir
        return env

    def health(self) -> Dict[str, Any]:
        """Fast non-spawning liveness check for HTTP /health probes."""
        executable = os.path.isfile(self.gcloud_path) and os.access(
            self.gcloud_path, os.X_OK
        )
        return {
            "status": "UP" if executable else "DOWN",
            "service": "udmi-gcloud",
            "gcloud_path": self.gcloud_path,
            "default_project": self.default_project,
            "default_timeout_sec": self.default_timeout_sec,
            "max_timeout_sec": self.max_timeout_sec,
        }

    def gcloud_status(self, timeout_sec: Optional[float] = None) -> Dict[str, Any]:
        """Return server-side gcloud SDK version, active config, account, and components."""
        effective_timeout = (
            self.default_timeout_sec if timeout_sec is None else timeout_sec
        )
        res = self.run_gcloud(["info", "--format=json"], timeout_sec=effective_timeout)
        if res["timed_out"]:
            raise RuntimeError(
                f"gcloud info timed out after {effective_timeout}s: {res['stderr'].strip()}"
            )
        if res["exit_code"] != 0:
            raise RuntimeError(
                f"gcloud info failed (exit {res['exit_code']}): {res['stderr'].strip()}"
            )
        try:
            info = json.loads(res["stdout"])
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"Failed to parse JSON output from gcloud info: {exc}"
            ) from exc

        basic = info.get("basic") or {}
        config = info.get("config") or {}
        paths = config.get("paths") or {}
        installation = info.get("installation") or {}

        return {
            "gcloud_path": self.gcloud_path,
            "sdk_version": basic.get("version"),
            "active_account": config.get("account"),
            "active_project": config.get("project"),
            "active_configuration": config.get("active_config_name"),
            "config_dir": paths.get("global_config_dir"),
            "universe_domain": config.get("universe_domain"),
            "components": installation.get("components") or {},
            "server_default_project": self.default_project,
            "duration_sec": res["duration_sec"],
        }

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
        """Execute gcloud with a structured argv list (no shell interpretation)."""
        if not isinstance(args, list) or not args:
            raise ValueError("'args' must be a non-empty list of strings.")
        for idx, item in enumerate(args):
            if not isinstance(item, str):
                raise ValueError(f"'args[{idx}]' must be a string.")
            if "\x00" in item:
                raise ValueError(f"'args[{idx}]' must not contain NUL characters.")
        if not args[0].strip():
            raise ValueError("'args[0]' must be a non-empty gcloud subcommand or flag.")
        if os.path.basename(args[0]) == "gcloud":
            raise ValueError(
                "Do not include the leading 'gcloud' executable in 'args'; "
                "pass only subcommands and flags (e.g., ['projects', 'list'])."
            )

        validated_project = _validate_optional_str("project", project)
        validated_format = _validate_optional_str("format", output_format)
        validated_impersonate = _validate_optional_str(
            "impersonate_service_account", impersonate_service_account
        )
        validated_config = _validate_optional_str("configuration", configuration)

        if stdin is not None and not isinstance(stdin, str):
            raise ValueError("'stdin' must be a string when provided.")

        if timeout_sec is None:
            effective_timeout = self.default_timeout_sec
        else:
            if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)):
                raise ValueError("'timeout_sec' must be a number.")
            effective_timeout = float(timeout_sec)
            if effective_timeout <= 0 or effective_timeout > self.max_timeout_sec:
                raise ValueError(
                    f"'timeout_sec' must be > 0 and <= {self.max_timeout_sec}."
                )

        if validated_project is not None and _has_flag(args, "--project"):
            raise ValueError(
                "Conflicting project specification: pass either 'project' parameter "
                "or '--project' in 'args', not both."
            )
        if validated_format is not None and _has_flag(args, "--format"):
            raise ValueError(
                "Conflicting format specification: pass either 'format' parameter "
                "or '--format' in 'args', not both."
            )
        if validated_impersonate is not None and _has_flag(
            args, "--impersonate-service-account"
        ):
            raise ValueError(
                "Conflicting impersonation specification: pass either "
                "'impersonate_service_account' parameter or "
                "'--impersonate-service-account' in 'args', not both."
            )
        if validated_config is not None and _has_flag(args, "--configuration"):
            raise ValueError(
                "Conflicting configuration specification: pass either 'configuration' "
                "parameter or '--configuration' in 'args', not both."
            )

        global_flags: List[str] = []
        effective_project = validated_project
        if effective_project is None and self.default_project is not None and not _has_flag(args, "--project"):
            effective_project = self.default_project
        if effective_project is not None:
            global_flags.append(f"--project={effective_project}")
        if validated_format is not None:
            global_flags.append(f"--format={validated_format}")
        if validated_impersonate is not None:
            global_flags.append(
                f"--impersonate-service-account={validated_impersonate}"
            )
        if validated_config is not None:
            global_flags.append(f"--configuration={validated_config}")

        cmd = [self.gcloud_path, *global_flags, *args]
        display_cmd = ["gcloud", *global_flags, *args]

        return self._execute_subprocess(
            cmd=cmd,
            display_cmd=display_cmd,
            stdin=stdin,
            timeout_sec=effective_timeout,
        )

    def _execute_subprocess(
        self,
        cmd: List[str],
        display_cmd: List[str],
        stdin: Optional[str],
        timeout_sec: float,
    ) -> Dict[str, Any]:
        """Run gcloud subprocess with process-group timeout and bounded capture."""
        start_time = time.monotonic()
        stdout_slot: List[Tuple[bytes, bool]] = []
        stderr_slot: List[Tuple[bytes, bool]] = []
        timed_out = False
        exit_code: Optional[int] = None

        with subprocess.Popen(
            cmd,
            shell=False,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.working_dir,
            env=self._build_env(),
            start_new_session=True,
        ) as proc:
            stdout_thread = threading.Thread(
                target=_read_bounded_stream,
                args=(proc.stdout, self.max_output_bytes, stdout_slot),
                daemon=True,
            )
            stderr_thread = threading.Thread(
                target=_read_bounded_stream,
                args=(proc.stderr, self.max_output_bytes, stderr_slot),
                daemon=True,
            )
            stdout_thread.start()
            stderr_thread.start()

            stdin_thread: Optional[threading.Thread] = None
            if stdin is not None and proc.stdin is not None:
                stdin_thread = threading.Thread(
                    target=_write_stdin_payload,
                    args=(proc.stdin, stdin.encode("utf-8")),
                    daemon=True,
                )
                stdin_thread.start()

            try:
                exit_code = proc.wait(timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                timed_out = True
                self._terminate_process_group(proc)

            stdout_thread.join(timeout=5.0)
            stderr_thread.join(timeout=5.0)
            if stdin_thread is not None:
                stdin_thread.join(timeout=2.0)

        stdout_bytes, stdout_truncated = (
            stdout_slot[0] if stdout_slot else (b"", False)
        )
        stderr_bytes, stderr_truncated = (
            stderr_slot[0] if stderr_slot else (b"", False)
        )
        duration_sec = round(time.monotonic() - start_time, 3)

        return {
            "command": display_cmd,
            "exit_code": exit_code,
            "stdout": stdout_bytes.decode("utf-8", errors="replace"),
            "stderr": stderr_bytes.decode("utf-8", errors="replace"),
            "timed_out": timed_out,
            "stdout_truncated": stdout_truncated,
            "stderr_truncated": stderr_truncated,
            "duration_sec": duration_sec,
        }

    @staticmethod
    def _terminate_process_group(proc: subprocess.Popen) -> None:
        """Terminate an entire process group cleanly, escalating to SIGKILL."""
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError:
            proc.terminate()
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
        # Always escalate SIGKILL to the process group in case any grandchild
        # trapped SIGTERM or outlived the session leader.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            if proc.poll() is None:
                proc.kill()
        if proc.poll() is None:
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
