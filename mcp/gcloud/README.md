[**UDMI**](../../) / [**MCP**](../) / [gcloud](#)

# UDMI gcloud MCP Server

Remote-ready Model Context Protocol (MCP `2025-03-26` Streamable HTTP) server wrapping the host-installed `gcloud` CLI.

## Design

- **Transport**: Canonical MCP Streamable HTTP at `POST /mcp` (with session lifecycle via `Mcp-Session-Id` and `DELETE /mcp`) plus `GET /health` for liveness probes.
- **Execution**: Runs the host `gcloud` binary directly via `execve` (`shell=False`) with structured argument arrays (`argv`)—immune to shell injection—and forces non-interactive headless environment flags (`CLOUDSDK_CORE_DISABLE_PROMPTS=1`, `CLOUDSDK_CORE_DISABLE_COLOR=1`, `CLOUDSDK_COMPONENT_MANAGER_DISABLE_UPDATE_CHECK=1`).
- **Authentication**: No MCP-layer auth is implemented; protect remote access with Cloud Run IAM, Identity-Aware Proxy (IAP), or an SSH port-forwarding tunnel. `gcloud` uses the server host's ambient GCP credentials (ADC, service account key, metadata server, or mounted gcloud config).

## Starting the Server

```bash
# Default bind: http://0.0.0.0:8089/mcp (health: http://0.0.0.0:8089/health)
bin/mcp_gcloud

# Explicit host, port, and default project
bin/mcp_gcloud --host 127.0.0.1 --port 8089 --default-project my-gcp-project
```

### CLI Options

| Flag | Environment Variable | Default | Description |
| :--- | :--- | :--- | :--- |
| `--host` | `MCP_GCLOUD_HOST` | `0.0.0.0` | HTTP bind host |
| `--port` | `PORT` | `8089` | HTTP bind port |
| `--gcloud-bin` | `GCLOUD_BIN` | `PATH` lookup | Explicit path to the `gcloud` executable |
| `--default-project` | `MCP_GCLOUD_DEFAULT_PROJECT` | *(none)* | Default `--project` applied when not supplied per call |
| `--gcloud-config-dir` | *(none)* | *(inherited)* | Explicit `CLOUDSDK_CONFIG` directory |
| `--working-dir` | *(none)* | *(inherited)* | Working directory for `gcloud` subprocesses |
| `--default-timeout` | *(none)* | `60.0` | Default per-command timeout in seconds |
| `--max-timeout` | *(none)* | `600.0` | Upper bound for per-call `timeout_sec` |
| `--max-output-bytes` | *(none)* | `1048576` | Max captured bytes per stream (`stdout`/`stderr`) |
| `--allowed-origins` | `MCP_GCLOUD_ALLOWED_ORIGINS` | localhost origins | Additional permitted `Origin` headers (DNS rebinding protection) |

## Connecting Remote Clients

### Direct / Cloud Run IAM / IAP

Point your remote MCP client at `https://<remote-host>/mcp` (or configure `mcp/gcloud/mcp_config.json`):

```json
{
  "mcpServers": {
    "udmi-gcloud": {
      "url": "https://<remote-host>/mcp"
    }
  }
}
```

### Over an SSH Tunnel

On the remote host where `gcloud` is authenticated:

```bash
bin/mcp_gcloud --host 127.0.0.1 --port 8089
```

From the client machine:

```bash
ssh -N -L 8089:127.0.0.1:8089 user@remote-host
```

Then connect your MCP client to `http://localhost:8089/mcp`.

### Python Client

```python
from mcp.gcloud.client import GcloudMcpClient

with GcloudMcpClient("http://localhost:8089/mcp") as client:
    print(client.gcloud_status())
    res = client.run_gcloud(["projects", "list"], output_format="json")
    print(res["exit_code"], res["stdout"])
```

## Tools

- **`run_gcloud`**: Execute any `gcloud` subcommand using a structured `args` array (without the leading `gcloud` binary). Optional parameters: `project`, `format`, `impersonate_service_account`, `configuration`, `stdin`, `timeout_sec`. Returns `{command, exit_code, stdout, stderr, timed_out, stdout_truncated, stderr_truncated, duration_sec}`. Non-zero exit codes and timeouts set MCP `isError: true` while still returning the structured output payload.
- **`gcloud_status`**: Inspect the server's `gcloud` binary path, SDK version, active account, active project, active configuration, config directory, universe domain, and installed components.
