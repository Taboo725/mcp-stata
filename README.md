# Stata MCP Server (mcp-stata)

English | [简体中文](README.zh-CN.md)

**mcp-stata** gives AI agents native control over a local Stata installation: run commands and do-files,
inspect data, read stored results and export graphs. It ships a skills catalog for common research work:
data audits, replication and robustness checks, publication QA, referee responses and modernizing legacy code.

This project continues [tmonk/mcp-stata](https://github.com/tmonk/mcp-stata), created by
[Thomas Monk](https://tdmonk.com) (London School of Economics), last updated upstream in May 2026. It is
developed independently on the `mine` branch and is not published to PyPI: the `mcp-stata` package there is
the original project. Install from this repository as shown below.

## What this version adds

Built for long empirical sessions, where batch mode (`StataMP /e do`) used to be the safer choice.
[PATCHES.md](PATCHES.md) records each change, why it was made and what it measured.

- **Long jobs without polling.** `stata_run(background=True)` returns `wait_cmd`; the host runs it as a
  background command, which prints the output, rc and error when Stata finishes. Live progress and stall
  diagnosis (`busy_silent` vs `possibly_stuck`) in between.
- **Parallel work.** `session_id="auto"` runs on a separate Stata process instead of queueing behind a busy one.
- **Survives restarts.** A task outlives the server that started it; its outcome is kept on disk.
- **Debug do-files in seconds.** `section="120-180"` or a `**#` bookmark reruns one part after the file's setup
  lines; `fresh=True` clears state a failed run left behind.
- **Compact results.** Each piece of output once, `include`d setup files not echoed, help pages budgeted,
  11 tools advertised by default, and a `dataset` line when the data in memory changes.
- **Fixes** for Windows worker start-up, `break`/cancel that never interrupted Stata, swallowed `capture`
  errors failing a run, and more.

## Prerequisites

- **Stata 17+** (MP, SE or BE), licensed and installed locally.
- **Python 3.11+** and [uv](https://docs.astral.sh/uv/).

> **Note on `pystata`**: the server uses the proprietary `pystata` module that ships with Stata and finds it
> automatically. The unrelated `pystata` package on PyPI is **not** it; do not install that.

## Install

```bash
uv tool install --from git+https://github.com/Taboo725/mcp-stata@mine mcp-stata
```

This puts two commands on your PATH: `mcp-stata` (the server) and `mcp-stata-wait` (waits for a background
task). Update with `uv tool upgrade mcp-stata`, while no MCP client is connected.

Register the server with your client (stdio transport):

```json
{
  "mcpServers": {
    "mcp-stata": { "command": "mcp-stata" }
  }
}
```

| Client | Where |
|---|---|
| Claude Code | `claude mcp add mcp-stata -- mcp-stata` |
| Claude Desktop | Settings → Developer → Edit Config (`claude_desktop_config.json`); restart afterwards |
| Codex | `~/.codex/config.toml`: `[mcp_servers.mcp-stata]` with `command = "mcp-stata"` |
| Cursor | `~/.cursor/mcp.json` or `.cursor/mcp.json` |
| Windsurf | `~/.codeium/windsurf/mcp_config.json`; refresh in the UI |
| Antigravity | Manage MCP Servers → View raw config (`mcp_config.json`) |
| VS Code | `.vscode/mcp.json`, top-level key `servers` instead of `mcpServers`, plus `"type": "stdio"` |

Launch the installed command rather than `uvx --from git+...`: `uvx` re-resolves the branch whenever it moved,
which can exceed a client's connect timeout (Claude Code allows 30s).

Then ask your agent to load the auto dataset and regress price on mpg.

## Configuration

This server attempts to automatically discover your Stata installation (supporting standard paths and StataNow).

If auto-discovery fails, set the `STATA_PATH` environment variable to your Stata executable:

```bash
# macOS example
export STATA_PATH="/Applications/StataNow/StataMP.app/Contents/MacOS/stata-mp"

# Windows example (cmd.exe)
set STATA_PATH="C:\Program Files\Stata18\StataMP-64.exe"
```

If you encounter write permission issues with temporary files (common on Windows), you can override the temporary directory location by setting `MCP_STATA_TEMP`:

```bash
# Example
export MCP_STATA_TEMP="/path/to/writable/temp"
```

The server will automatically try the following locations in order of preference:
1. `MCP_STATA_TEMP` environment variable
2. System temporary directory
3. `~/.mcp-stata/temp`
4. Current working directory subdirectory (`.tmp/`)

### Behaviour settings

| Variable | Default | Effect |
|---|---|---|
| `MCP_STATA_TOOLS` | core | Also advertise `research`, `tests` or `all` tools |
| `MCP_STATA_ALLOWED_ROOTS` | | Extra directories do-files may run from (beyond the project, cwd and temp) |
| `MCP_STATA_MAX_AUTO_SESSIONS` | 3 | Separate Stata processes `session_id="auto"` may start |
| `MCP_STATA_AUTO_BACKGROUND_AFTER` | 60 | Seconds before a synchronous run continues in the background; `0` never |
| `MCP_STATA_TASK_WAIT_MAX` | 1800 | Longest single `stata_task_status(wait=True)` |
| `MCP_STATA_TASK_DIR` | `~/.mcp-stata/tasks` | Where task records and outcomes are kept (7 days) |
| `MCP_STATA_HELP_MAX_CHARS` | 4000 | Budget for one `stata_get_help` page; `0` unlimited |
| `MCP_STATA_SESSION_INIT_TIMEOUT` | 45 | Seconds to wait for a new Stata session to start |

### Startup Do Files

When a session starts, MCP-Stata loads startup do files in the same order as native Stata:

1. **`MCP_STATA_STARTUP_DO_FILE`** (env var) — one or more custom do files, separated by `:` (Unix) or `;` (Windows).
2. **`sysprofile.do`** — the first one found along the Stata search path.
3. **`profile.do`** — the first one found along the Stata search path.

The search path mirrors native Stata: Stata install directory, current working directory, then the ado-path (PERSONAL, SITE, PLUS, OLDPLACE, ...). Only the first `sysprofile.do` and first `profile.do` found are executed, matching native Stata behavior. All paths are deduplicated so the same file is never run twice.

If a command clears programs (`clear all`, `clear programs`, or `program drop _all`), MCP-Stata automatically re-executes the startup files so that any programs they defined remain available. To disable this and let `clear all` behave exactly as in native Stata (programs are lost), set:

```
MCP_STATA_NO_RELOAD_ON_CLEAR=1
```

If you prefer, add these variables to your MCP config's `env` for any IDE shown below. It's optional and only needed when discovery cannot find Stata.

Optional `env` example (add inside your MCP server entry):

```json
"env": {
  "STATA_PATH": "/Applications/StataNow/StataMP.app/Contents/MacOS/stata-mp",
  "MCP_STATA_STARTUP_DO_FILE": "/path/to/my/startup.do",
  "MCP_STATA_NO_RELOAD_ON_CLEAR": "1"
}
```

## Skills Catalog

The toolkit includes a catalog of "Skills", providing domain knowledge to AI agents.

- **Base Skill**: [plugin/skills/stata-toolkit/SKILL.md](plugin/skills/stata-toolkit/SKILL.md) — Main Stata toolkit dispatcher.
- **Modernize Skill**: [plugin/skills/stata-modernize/SKILL.md](plugin/skills/stata-modernize/SKILL.md) — Replaces legacy Stata patterns (i.e. prefer frames over `preserve`, `restore`.)
- **Replication Skill**: [plugin/skills/stata-replication/SKILL.md](plugin/skills/stata-replication/SKILL.md) — Reproducibility and robustness workflows.
- **Data Audit Skill**: [plugin/skills/stata-data-audit/SKILL.md](plugin/skills/stata-data-audit/SKILL.md) — Dataset QA and sanity checks.
- **Publication QA Skill**: [plugin/skills/stata-publication-qa/SKILL.md](plugin/skills/stata-publication-qa/SKILL.md) — Tables and figures for paper readiness.
- **Environment Diagnose Skill**: [plugin/skills/stata-environment-diagnose/SKILL.md](plugin/skills/stata-environment-diagnose/SKILL.md) — Setup and platform troubleshooting.
- Additional plugin skills cover basic causal inference, table building, power analysis, data provenance, and referee-response work.

## Tools Available (from server.py)

The eleven tools below are advertised by default. The research toolkit (`stata_research_audit`,
`stata_estimation_plan`, `stata_compare_specs`, `stata_publication_check`,
`stata_project_reproducibility_report`) and the statest tools (`stata_run_tests`, `stata_run_test`,
`stata_discover_tests`, `stata_get_test_results`) are opt-in: set `MCP_STATA_TOOLS` to `research`, `tests`,
`research,tests` or `all`.

* `stata_run(code, is_file=False, background=False, session_id="default", filter_pattern=None, section=None, fresh=False, ...)`: Execute Stata commands or a `.do` file. Less common arguments: `echo`, `echo_includes`, `exclude_pattern`, `max_output_lines`, `cwd`, `trace`, `raw`, `strip_smcl`, `read_only`, `allow_unsafe_paths`, `as_json`.
  - Set `is_file=True` to treat `code` as an absolute path to a `.do` file; `section="120-180"` or a `**#`
    bookmark runs only that part, after the file's setup lines.
  - `session_id="auto"` runs on an idle separate Stata process; `fresh=True` runs `clear all` first.
  - `filter_pattern` returns only matching lines. Output over 5,000 characters keeps a short head and a long
    tail; the rest stays in the log.
  - Set `background=True` to start long jobs asynchronously. It returns `task_id` and `wait_cmd`, a shell
    command (`mcp-stata-wait <task_id>`) that blocks until the task ends, prints its output, rc and error, and exits
    0 on success. Run it as the host's background command: the host wakes the agent when it exits, and the wait
    costs no context.
  - Results include `dataset` (e.g. `"census.dta: 4,173,655 obs, 52 vars"`) when the data in memory changed.
  - Always writes output to a temporary log file and emits `notifications/logMessage` containing `{"event":"log_path","path":"..."}`.
  - May emit `notifications/progress` when the client provides a progress token/callback.
* `stata_task_status(task_id, wait=False, timeout=60.0, poll_interval=1.0, tail_lines=0)`: Query or wait on background task status.
* `stata_control(action, id)`: Control active work.
  - `action="break"` with `id=<session_id>` to interrupt a running session.
  - `action="cancel"` with `id=<task_id>` to cancel a background task.
* `stata_read_log(path, offset=0, max_bytes=262144, tail_lines=0, query=None, before=2, after=2, case_sensitive=False, regex=False, max_matches=50)`: Read, tail, or search a log file.
* `stata_load_data(source, clear=True, as_json=True, raw=False, max_output_lines=None, session_id="default")`: Heuristic loader (sysuse/webuse/use/path/URL) for the specified session.
* `stata_inspect_data(action, query=None, variables=None, start=0, count=50, session_id="default")`: Unified data inspector.
  - `action`: `describe`, `codebook`, `summary`, `search`, `list`, `get`, or **`lint`**.
  - `lint`: performs static analysis of `.do` and `.ado` files for modern best practices.
* `stata_manage_graphs(action, graph_name=None, format="svg", session_id="default")`: Graph management (`list`, `export`, `export_all`).
* `stata_get_results(session_id="default", include_formatting=False, include_matrices=True, matrix_max_rows=200, matrix_max_cols=200, include_mata=False, as_json=True)`: Unified stored-results tool for coherent structured `r()`/`e()`/`s()` payloads with optional structured Mata snapshot.
* `stata_get_help(topic, plain_text=False, merge_paragraphs=True, session_id="default")`: Markdown or plain-text Stata help.
* `stata_manage_session(action, session_id="default", code=None, since_command=None)`: Session lifecycle, state history, and UI channel orchestration.
  - `action`: `create`, `stop`, `list`, `set_profile`, `history_diff`, `history_stats`, `get_ui_channel`, or **`detect`**.
  - `detect`: Returns metadata about the Stata installation (version, flavor, OS) and optionally SSC packages.
  - `history_diff` returns tracked changes in variables/macros and dataset dimensions.
  - `history_stats` returns retained window metadata (`history_size`, `earliest_command`, `latest_command`, `max_history_entries`).
* `stata_doctor(session_id="default")`: Diagnose the server and the Stata environment.

### Common action examples

```python
# Session lifecycle
stata_manage_session(action="create", session_id="analysis")
stata_manage_session(action="list")
stata_manage_session(action="stop", session_id="analysis")

# Session history tracking
stata_manage_session(action="history_stats", session_id="analysis")
stata_manage_session(action="history_diff", session_id="analysis")
stata_manage_session(action="history_diff", session_id="analysis", since_command=42)

# Run a do-file (replacement for run_do_file)
stata_run("/path/to/analysis.do", is_file=True, session_id="analysis")

# Data inspection (describe, codebook, variable list)
stata_inspect_data(action="describe", session_id="analysis")
stata_inspect_data(action="codebook", query="price", session_id="analysis")
stata_inspect_data(action="list", session_id="analysis")

# Graph operations
stata_manage_graphs(action="list", session_id="analysis")
stata_manage_graphs(action="export", graph_name="Graph", format="png", session_id="analysis")
stata_manage_graphs(action="export_all", session_id="analysis")

# Help and stored results
stata_get_help(topic="regress", session_id="analysis")
stata_get_results(session_id="analysis", include_mata=True)

# UI data browser channel
stata_manage_session(action="get_ui_channel", session_id="analysis")

# Interrupt / cancel / background status
stata_control(action="break", id="analysis")
stata_run("/path/to/long_job.do", is_file=True, background=True)  # -> task_id, wait_cmd
# shell, as a background command:  mcp-stata-wait <task_id>
stata_task_status(task_id="...", wait=True, timeout=30)  # hosts without background commands
stata_control(action="cancel", id="...")
```

### Cancellation

- Clients may cancel an in-flight request by sending the MCP notification `notifications/cancelled` with `params.requestId` set to the original tool call ID.
- Client guidance:
  1. Pass a `_meta.progressToken` when invoking the tool if you want progress updates (optional).
  2. If you need to cancel, send `notifications/cancelled` with the same requestId. You may also stop tailing the log file path once you receive cancellation confirmation (the tool call will return an error indicating cancellation).
  3. Be prepared for partial output in the log file; cancellation is best-effort and depends on Stata surfacing `BreakError`.

### Output and results behavior

- `stata_run` defaults to `strip_smcl=True`, so responses are plain-text oriented unless you explicitly disable stripping.
- `stata_get_results` returns structured stored results and can include Mata state (`include_mata=True`) with typed object/function payloads suitable for downstream programmatic checks.

Resources exposed for MCP clients:

* `stata://data/summary` → `summarize`
* `stata://data/metadata` → `describe`
* `stata://graphs/list` → graph list (resource handler delegates to `stata_manage_graphs(action="list")`)
* `stata://variables/list` → variable list (resource wrapper)
* `stata://results/stored` → stored `r()`/`e()`/`s()` results

## UI-only Data Browser (Local HTTP API)

This server also hosts a **localhost-only HTTP API** intended for a VS Code extension UI to browse data at high volume (paging, filtering) without sending large payloads over MCP.

Important properties:

- **Loopback only**: binds to `127.0.0.1`.
- **Bearer auth**: every request requires an `Authorization: Bearer <token>` header.
- **Short-lived tokens**: clients should call `stata_manage_session(action="get_ui_channel")` to obtain a fresh token as needed.
- **Session Isolate**: caches (views, sorting) are isolated per `sessionId`.
- **No Stata dataset mutation** for browsing/filtering:
  - No generated variables.
  - Paging uses `sfi.Data.get`.
  - Filtering is evaluated in Python over chunked reads.

### Discovery via MCP (`stata_manage_session`)

Call the MCP tool `stata_manage_session(action="get_ui_channel")` and parse the JSON:

```json
{
  "baseUrl": "http://127.0.0.1:53741",
  "token": "...",
  "expiresAt": 1730000000,
  "capabilities": {
    "dataBrowser": true,
    "filtering": true,
    "sorting": true,
    "arrowStream": true
  }
}
```

Server-enforced limits (current defaults):

- **maxLimit**: 500
- **maxVars**: 32,767
- **maxChars**: 500
- **maxRequestBytes**: 1,000,000
- **maxArrowLimit**: 1,000,000 (specific to `/v1/arrow`)

### Endpoints

All endpoints are under `baseUrl` and require the bearer token.

- `GET /v1/dataset?sessionId=default`
  - Returns dataset identity and basic state (`id`, `frame`, `n`, `k`) for the given session.
- `GET /v1/vars?sessionId=default`
  - Returns full variable list with labels, types, and formats.
- `POST /v1/page`
  - Paged data retrieval. Supports `sortBy`, `filterExpr` (ephemeral), and `sessionId`.
- `POST /v1/arrow`
  - Returns a binary Arrow IPC stream (same input as `/v1/page`).
- `POST /v1/views`
  - Create a long-lived filtered view. Returns a `viewId`. Requires `sessionId`.
- `POST /v1/views/<viewId>/page`
  - Paged retrieval from a previously created view. Supports `sortBy` and `sessionId`.
- `POST /v1/views/:viewId/arrow`
  - Returns a binary Arrow IPC stream from a filtered view.
- `DELETE /v1/views/:viewId`
  - Deletes a view handle.
- `POST /v1/filters/validate`
  - Validates a filter expression.

### Paging request example

```bash
curl -sS \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"datasetId":"...","frame":"default","offset":0,"limit":50,"vars":["price","mpg"],"includeObsNo":true,"maxChars":200}' \
  "$BASE_URL/v1/page"
```

#### Sorting

The `/v1/page` and `/v1/views/:viewId/page` endpoints support sorting via the optional `sortBy` parameter:

```bash
# Sort by price ascending
curl -sS \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"datasetId":"...","offset":0,"limit":50,"vars":["price","mpg"],"sortBy":["price"]}' \
  "$BASE_URL/v1/page"

# Sort by price descending
curl -sS \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"datasetId":"...","offset":0,"limit":50,"vars":["price","mpg"],"sortBy":["-price"]}' \
  "$BASE_URL/v1/page"

# Multi-variable sort: foreign ascending, then price descending
curl -sS \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"datasetId":"...","offset":0,"limit":50,"vars":["foreign","price","mpg"],"sortBy":["foreign","-price"]}' \
  "$BASE_URL/v1/page"
```

**Sort specification format:**
- `sortBy` is an array of strings (variable names with optional prefix)
- No prefix or `+` prefix = ascending order (e.g., `"price"` or `"+price"`)
- `-` prefix = descending order (e.g., `"-price"`)
- Multiple variables are supported for multi-level sorting
- Uses the native Rust sorter when available, with a Polars fallback

**Sorting with filtered views:**
- Sorting is fully supported with filtered views
- The sort is computed in-memory over the sort columns, then filtered indices are re-applied
- Example: Filter for `price < 5000`, then sort descending by price

```bash
# Create a filtered view
curl -sS \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"datasetId":"...","frame":"default","filterExpr":"price < 5000"}' \
  "$BASE_URL/v1/views"
# Returns: {"view": {"id": "view_abc123", "filteredN": 37}}

# Get sorted page from filtered view
curl -sS \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"offset":0,"limit":50,"vars":["price","mpg"],"sortBy":["-price"]}' \
  "$BASE_URL/v1/views/view_abc123/page"
```

Notes:

- `datasetId` is used for cache invalidation. If the dataset changes due to running Stata commands, the server will report a new dataset id and view handles become invalid.
- Filter expressions are evaluated in Python using values read from Stata via `sfi.Data.get`. Use boolean operators like `==`, `!=`, `<`, `>`, and `and`/`or` (Stata-style `&`/`|` are also accepted).
- Sorting does **not** mutate the dataset order in Stata; it computes sorted indices for the response and caches them for subsequent requests.
- The Rust sorter is the primary implementation; Polars is used only as a fallback when the native extension is unavailable.

## License

This project is licensed under the GNU Affero General Public License v3.0 or later, as is the original
[tmonk/mcp-stata](https://github.com/tmonk/mcp-stata) by Thomas Monk on which it is based.
See the LICENSE file for the full text.

## Error reporting

- All tools that execute Stata commands support JSON envelopes (`as_json=true`) carrying:
  - `rc` (from r()/c(rc)), `stdout`, `stderr`, `message`, optional `line` (when Stata reports it), `command`, optional `log_path` (for log-file streaming), and a `snippet` excerpt of error output.
- Stata-specific cues are preserved:
  - `r(XXX)` codes are parsed when present in output.
  - “Red text” is captured via stderr where available.
  - `trace=true` adds `set trace on` around the command/do-file to surface program-defined errors; the trace is turned off afterward.

## Logging

Set `MCP_STATA_LOGLEVEL` (e.g., `DEBUG`, `INFO`) to control server logging. Logs include discovery details (edition/path) and command-init traces for easier troubleshooting.

## Development & Contributing

For detailed information on building, testing, and contributing to this project, see [CONTRIBUTING.md](CONTRIBUTING.md).

Quick setup:

```bash
# Install dependencies
uv sync --extra dev --no-install-project

# Run tests (requires Stata)
pytest

# Run tests without Stata
pytest -v -m "not requires_stata"

# Build the package
python -m build
```
