# MCP client config examples

Replace paths with your local checkout or installed command. The snippets below
avoid secrets and use placeholder paths; copy the shape, then replace the paths
with your own absolute paths. For example, replace `<PROJECTS_ROOT>` with
`/home/you/Projects` on Linux or `C:/Users/you/Projects` on Windows. Use forward
slashes in the JSON examples below. If specifying multiple allowed roots,
separate them with semicolons on either platform.

## Claude Desktop / Claude app

Use this shape in the app MCP server configuration file. This is the safest
starting point after installing the package from PyPI.

```json
{
  "mcpServers": {
    "codex-control-plane-mcp": {
      "command": "codex-control-plane-mcp",
      "args": [],
      "env": {
        "CODEX_PROJECTS_ROOT": "<PROJECTS_ROOT>",
        "CODEX_ALLOWED_ROOTS": "<PROJECTS_ROOT>",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

## Cursor

Cursor also accepts the standard `mcpServers` map. Add this to your Cursor MCP
configuration, then restart Cursor or reload MCP servers from settings.

```json
{
  "mcpServers": {
    "codex-control-plane-mcp": {
      "command": "codex-control-plane-mcp",
      "args": [],
      "env": {
        "CODEX_PROJECTS_ROOT": "<PROJECTS_ROOT>",
        "CODEX_ALLOWED_ROOTS": "<PROJECTS_ROOT>",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

## VS Code MCP clients

For VS Code extensions that read an MCP server map, use the same stdio command.
Keep the command as an executable and put runtime options in `env` instead of
embedding shell-specific syntax.

```json
{
  "mcpServers": {
    "codex-control-plane-mcp": {
      "command": "codex-control-plane-mcp",
      "args": [],
      "env": {
        "CODEX_PROJECTS_ROOT": "<PROJECTS_ROOT>",
        "CODEX_ALLOWED_ROOTS": "<PROJECTS_ROOT>",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

## Local checkout

Use a local checkout when developing this repository or testing unreleased
changes. Replace `<CHECKOUT>` with the absolute path to this repository. If
the client cannot find the desired `python` on its PATH, use the absolute path
to your Python interpreter as `command`.

```json
{
  "mcpServers": {
    "codex-control-plane-mcp": {
      "command": "python",
      "args": ["-m", "codex_control_plane_mcp.server"],
      "cwd": "<CHECKOUT>",
      "env": {
        "CODEX_CONTROL_PLANE_MCP_CONFIG": "<CHECKOUT>/examples/codex-control-plane-mcp.config.json",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

## Installed package

This is the smallest installed-package config. Add `CODEX_PROJECTS_ROOT` and
`CODEX_ALLOWED_ROOTS` so the server has an explicit project boundary.

```json
{
  "mcpServers": {
    "codex-control-plane-mcp": {
      "command": "codex-control-plane-mcp",
      "env": {
        "CODEX_PROJECTS_ROOT": "<PROJECTS_ROOT>",
        "CODEX_ALLOWED_ROOTS": "<PROJECTS_ROOT>",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

## Central worker mode

Use this split when several MCP clients share one Codex Desktop/app-server
session. Client entries submit work and poll status; one separate worker process
executes queued operations.

Client config:

```json
{
  "mcpServers": {
    "codex-control-plane-mcp": {
      "command": "codex-control-plane-mcp",
      "args": [],
      "env": {
        "CODEX_MCP_EXECUTION_MODE": "client",
        "CODEX_MCP_STATE_DB": "<CHECKOUT>/state/codex-mcp-state.sqlite3",
        "CODEX_PROJECTS_ROOT": "<PROJECTS_ROOT>",
        "CODEX_ALLOWED_ROOTS": "<PROJECTS_ROOT>",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

Run the worker from the repository root. If you use a different database
location, set it to the same absolute path in both the client and the worker.

Bash (Linux/macOS):

```bash
export CODEX_MCP_EXECUTION_MODE=worker
export CODEX_MCP_STATE_DB="$PWD/state/codex-mcp-state.sqlite3"
export CODEX_PROJECTS_ROOT="$HOME/Projects"
export CODEX_ALLOWED_ROOTS="$HOME/Projects"
codex-control-plane-mcp-worker
```

PowerShell (Windows, `pwsh`):

```powershell
$env:CODEX_MCP_EXECUTION_MODE = "worker"
$env:CODEX_MCP_STATE_DB = Join-Path (Get-Location) "state/codex-mcp-state.sqlite3"
$env:CODEX_PROJECTS_ROOT = "$HOME/Projects"
$env:CODEX_ALLOWED_ROOTS = "$HOME/Projects"
codex-control-plane-mcp-worker
```

## Native permission inheritance

To let Codex resolve permissions for each repository, add the following entry
to the server's `env` map:

```json
{
  "CODEX_MCP_PERMISSION_MODE": "inherit"
}
```

In central worker mode, also set this variable before starting the worker:

Bash:

```bash
export CODEX_MCP_PERMISSION_MODE=inherit
```

PowerShell (`pwsh`):

```powershell
$env:CODEX_MCP_PERMISSION_MODE = "inherit"
```

Keep the existing `CODEX_ALLOWED_ROOTS` allowlist. Configure permission profiles
in Codex, not in the MCP client.

## Admin helper

```text
codex-control-plane-mcp-admin init --state-db state/codex-mcp-state.sqlite3 --projects-root "$HOME/Projects"
```

The helper prints a ready MCP config JSON block and can install the bundled
Codex hooks.

## Smoke prompt

```text
MCP LIVE TEST / DO NOT MODIFY FILES

Read-only smoke test. Do not edit files or run destructive commands. Reply with
one short sentence confirming that the MCP server can reach Codex.
```
