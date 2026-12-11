# Contributing

Thanks for helping improve `codex-control-plane-mcp`.

## Development setup

Use Python 3.11 or newer. If Linux/macOS only provides `python3`, use it
to create the virtual environment.

```text
git clone https://github.com/aresyn/codex-control-plane-mcp.git
cd codex-control-plane-mcp
python -m venv .venv
```

**Bash (Linux/macOS):**

```bash
source .venv/bin/activate
```

**PowerShell (Windows, `pwsh`):**

```powershell
.\.venv\Scripts\Activate.ps1
```

Then, in either shell:

```text
python -m pip install -e ".[dev]"
```

Run the core checks before sending a pull request:

```text
python -m pytest -q
python -m compileall -q codex_control_plane_mcp tests scripts
git diff --check
```

## Design rules

- Keep write/control operations on the Codex app-server path.
- Do not mutate Codex internal SQLite databases or transcript files.
- Durable work must be asynchronous and pollable.
- Public tool errors must use structured MCP payloads.
- Do not log secrets, raw API keys, raw secret answers, or full sensitive prompts.
- Keep stdout reserved for MCP JSON-RPC frames.

## Pull requests

Good pull requests include:

- a small behavior summary
- tests for changed behavior
- documentation updates when public behavior changes
- the output of the checks above

Live tests that use a real Codex Desktop/app-server environment are optional for
external contributors, but required before maintainers cut a release.
