# Source File Map

Quick reference for agents modifying this codebase.

## Core

| File | Purpose |
|---|---|
| `src/agentjail/config.py` | `AgentjailSettings` (pydantic-settings). All tunable values, from `AGENTJAIL_*` env vars over the YAML file found by `config_file()`. Includes `runner` field, `bind_mount_ro` list, and `resources_dir`. |
| `src/agentjail/server.py` | `create_app()` — instantiates settings, manager, MCP, and FastAPI. Mounts MCP at `/mcp`. |
| `src/agentjail/cli.py` | Typer CLI entry point. Calls `run_server()`. |
| `src/agentjail/state.py` | `StateManager` — JSON state file with `filelock` + atomic writes via `os.replace()`. |

## Sandbox

| File | Purpose |
|---|---|
| `src/agentjail/sandbox/lease.py` | In-memory execution lease identity/deadline and public lease grant models. |
| `src/agentjail/sandbox/process.py` | Shared process sessions, cancellation, timeout and bounded output supervision. |
| `src/agentjail/sandbox/models.py` | Pydantic models: `SandboxConfig`, `SandboxState`, `ExecResult`, `FileInfo`, `StateFile`. |
| `src/agentjail/sandbox/manager.py` | `SandboxManager` — all sandbox lifecycle + filesystem operations. Selects runner based on `settings.runner`. |
| `src/agentjail/sandbox/nsjail.py` | `NsjailRunner` — builds nsjail CLI args and runs subprocess. `_build_args()` is where all nsjail flags are assembled. |
| `src/agentjail/sandbox/chroot.py` | `ChrootRunner` — chroot + user-namespace sandbox. `setup_sandbox()` copies system dirs, `run_command()` invokes the helper. |
| `src/agentjail/sandbox/_chroot_exec.py` | Helper script invoked as subprocess by `ChrootRunner`. Performs unshare → uid map → chroot → rlimits → fork → execve. |
| `src/agentjail/sandbox/bare.py` | `BareRunner` — no-isolation runner. Runs commands directly as subprocesses. For prototyping / locked-down K8s. |
| `src/agentjail/sandbox/filesystem.py` | Host-side filesystem operations. `fs_read`, `fs_write_file`, `fs_stat`, `fs_list`, `fs_mkdir` and `fs_delete` walk from the sandbox root by directory descriptor and never follow symbolic links. `fs_write` (uploads) and `_resolve_safe()` (hosted files) work in directories sandboxed code cannot write. |
| `src/agentjail/sandbox/egress.py` | Allowlisted egress: host pattern parsing (`parse_rule`), `EgressPolicy` (host/port and resolved-address checks) and `EgressProxy`, the HTTP/CONNECT proxy served on a per-command Unix socket by `serve()`. |
| `native/agentjail_egress.c` | The in-jail forwarder `agentjail-egress`, built statically in both Dockerfiles. Listens on jail loopback, relays to the proxy socket, runs the command and returns its status. |
| `src/agentjail/sandbox/resources.py` | Glob matching for per-sandbox resource selection. `matches()` / `selected_paths()` drive the `sandbox_resources` listing; `mount_roots()` collapses a selection to the shallowest paths for `NsjailRunner` to bind-mount. |

## API

| File | Purpose |
|---|---|
| `src/agentjail/api/auth.py` | ASGI bearer authentication covering REST and mounted MCP. |
| `src/agentjail/api/app.py` | FastAPI app factory. Registers route modules. |
| `src/agentjail/api/routes/sandbox.py` | REST routes: create, inspect, stop, remove. |
| `src/agentjail/api/routes/exec.py` | REST routes: shell (via /bin/sh -c). |
| `src/agentjail/api/routes/filesystem.py` | REST routes: upload, direct download, host-file prepare + hosted fetch, and the leased filesystem API (read, write, delete, stat, list, mkdir). |
| `src/agentjail/api/routes/state.py` | REST route: raw state file dump (to be removed). |
| `src/agentjail/mcp/server.py` | FastMCP tool definitions (10 tools). Uses global `_manager`. |

## Infrastructure

| File | Purpose |
|---|---|
| `config/agentjail.example.yaml` | Example service config file; checked by `tests/unit/test_config_file.py`. |
| `config/nsjail_default.cfg` | Reference/documentation nsjail config (NOT used at runtime — args built in Python). |
| `Dockerfile` | Production image — 3-stage build (nsjail + agentjail-builder + runtime). Produces self-contained `/opt/agentjail` tree that can be `COPY --from`'d into any image. Runs as non-root `service` user. |
| `Dockerfile.verify` | Local regression image: patched source over the digest-pinned baseline runtime. Not a production release. |
| `dev.dockerfile` | Dev image — uses `python:3.14-slim`, runs as `service` user, has `--reload`. |
| `default.env` | Default environment variables for docker-compose. |

## Example Dockerfiles

| File | Purpose |
|---|---|
| `docs/examples/Dockerfile.python` | Example user image — adds Python 3.12 + packages for sandbox use. |
| `docs/examples/Dockerfile.go` | Example user image — adds Go toolchain for sandbox use. |
| `docs/examples/Dockerfile.bun` | Example user image — adds Bun runtime for sandbox use. |
