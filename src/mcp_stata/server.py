from __future__ import annotations
import anyio
import asyncio
import inspect
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.utilities import logging as fastmcp_logging
import mcp.types as types
from .stata_client import StataClient
from .models import (
    ErrorEnvelope,
    CommandResponse,
    DataResponse,
    GraphListResponse,
    VariableInfo,
    VariablesResponse,
    GraphInfo,
    GraphExport,
    GraphExportResponse,
    SessionInfo,
    SessionListResponse,
    ToolEnvelope,
    ArtifactRef,
    LogRef,
    LogReadResult,
    LogMatch,
    TaskResult,
    SCHEMA_VERSION,
)
from .sessions import SessionManager
from .linter import StataLinter
import logging
import sys
import json
import os
import mimetypes
import multiprocessing
import re
import tempfile
import traceback
import uuid
from functools import wraps
from pathlib import Path
from typing import Any, Optional, Dict
import threading
import time

from .ui_http import UIChannelManager
from .toolkit_catalog_data import SKILLS, SKILL_BY_ID, CHECKLISTS
from .statest import runner as statest_runner
from .fastmcp_schema_slim import install_slim_tool_schemas
from .fastmcp_text_compact import install_compact_fastmcp_tool_text, prune_envelope
from . import dofile, task_progress, task_store, wait as task_wait
from .smcl.smcl2html import strip_smcl
from contextlib import asynccontextmanager



_IMPORTED_AT = time.monotonic()

# Configure logging
logger = logging.getLogger("mcp-stata")
payload_logger = logging.getLogger("mcp-stata.payloads")
_LOGGING_CONFIGURED = False

def get_server_version() -> str:
    """Determine the server version from package metadata or fallback."""
    try:
        return version("mcp-stata")
    except PackageNotFoundError:
        # If not installed, try to find version in pyproject.toml near this file
        try:
            # We are in src/mcp_stata/server.py, pyproject.toml is at ../../pyproject.toml
            base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            pyproject_path = os.path.join(base_dir, "pyproject.toml")
            if os.path.exists(pyproject_path):
                with open(pyproject_path, "r") as f:
                    content = f.read()
                    match = re.search(r'^version\s*=\s*["\']([^"\']+)["\']', content, re.MULTILINE)
                    if match:
                        return match.group(1)
        except Exception:
            pass
        return "unknown"

SERVER_VERSION = get_server_version()

def setup_logging():
    global _LOGGING_CONFIGURED
    if _LOGGING_CONFIGURED:
        return
    _LOGGING_CONFIGURED = True
    log_level = os.getenv("MCP_STATA_LOGLEVEL", "DEBUG").upper()
    fmt = logging.Formatter("[mcp-stata] [%(name)s] %(levelname)s: %(message)s")
    app_handler = logging.StreamHandler(sys.stderr)
    app_handler.setLevel(getattr(logging, log_level, logging.DEBUG))
    app_handler.setFormatter(fmt)

    mcp_handler = logging.StreamHandler(sys.stderr)
    mcp_handler.setLevel(getattr(logging, log_level, logging.DEBUG))
    mcp_handler.setFormatter(fmt)

    payload_handler = logging.StreamHandler(sys.stderr)
    payload_handler.setLevel(getattr(logging, log_level, logging.DEBUG))
    payload_handler.setFormatter(fmt)

    root_logger = logging.getLogger()
    root_logger.handlers = []
    root_logger.setLevel(logging.WARNING)

    for name, item in logging.root.manager.loggerDict.items():
        if not isinstance(item, logging.Logger):
            continue
        # Our own modules keep a handler; third-party loggers go quiet.
        item.handlers = [app_handler] if name.startswith("mcp_stata") else []
        item.propagate = False
        if item.level == logging.NOTSET:
            item.setLevel(getattr(logging, log_level, logging.DEBUG))

    logger.handlers = [app_handler]
    logger.propagate = False

    payload_logger.handlers = [payload_handler]
    payload_logger.propagate = False

    mcp_logger = logging.getLogger("mcp.server")
    mcp_logger.handlers = [mcp_handler]
    mcp_logger.propagate = False
    mcp_logger.setLevel(getattr(logging, log_level, logging.DEBUG))

    mcp_lowlevel = logging.getLogger("mcp.server.lowlevel.server")
    mcp_lowlevel.handlers = [mcp_handler]
    mcp_lowlevel.propagate = False
    mcp_lowlevel.setLevel(getattr(logging, log_level, logging.DEBUG))

    mcp_root = logging.getLogger("mcp")
    mcp_root.handlers = [mcp_handler]
    mcp_root.propagate = False
    mcp_root.setLevel(getattr(logging, log_level, logging.DEBUG))
    if logger.level == logging.NOTSET:
        logger.setLevel(getattr(logging, log_level, logging.DEBUG))

    logger.info("server starting")
    logger.info("version: %s", SERVER_VERSION)
    logger.info("STATA_PATH env at startup: %s", os.getenv("STATA_PATH", "<not set>"))
    logger.info("LOG_LEVEL: %s", log_level)



@asynccontextmanager
async def _warm_default_session(_app: FastMCP):
    """Start the default Stata session without holding up the MCP handshake.

    Stata's first start can take longer than a host's connect timeout (Claude
    Code allows 30s), and the server used to finish it before serving at all.
    Now the handshake completes at once; the first call on ``default`` waits
    for the session if it is still starting.
    """
    logger.info("MCP serving %.2fs after server import", time.monotonic() - _IMPORTED_AT)

    async def _start() -> None:
        try:
            await session_manager.start()
        except Exception as exc:
            logger.warning("Default Stata session failed to start; the next call retries: %s", exc)

    warmup = asyncio.create_task(_start())
    try:
        yield {}
    finally:
        warmup.cancel()


# Initialize FastMCP
SERVER_INSTRUCTIONS = """\
Run Stata with stata_run(code=..., is_file=False), not batch mode (StataMP /e do):
- Data stays in memory between calls. `use` a large file once, then try specifications as
  short snippets (preserve/restore around destructive steps) instead of rereading it each run.
- Debug a do-file: stata_run(code=<path>, is_file=True, section="120-180" or a `**#` bookmark)
  reruns only that part, after the file's setup lines.
- Long job or pipeline (one master do-file of `do` lines; Stata stops at the first error):
  stata_run(..., background=True) returns task_id and wait_cmd. Run wait_cmd as a background
  shell command: it waits without polling, then prints output, rc and error (exit 0 = success).
  Stop it with stata_control(action="cancel", id=task_id).
- In parallel with a running job: session_id="auto" (a separate Stata; it starts empty).
  fresh=True clears state a failed run left behind (open postfiles, data).
- Long output: filter_pattern="<regex>", or stata_read_log(query=...).
"""

mcp = FastMCP("mcp-stata", instructions=SERVER_INSTRUCTIONS, lifespan=_warm_default_session)
# Set version on the underlying server to expose it in InitializeResult
mcp._mcp_server.version = SERVER_VERSION
install_compact_fastmcp_tool_text()
# Must precede the @mcp.tool decorators below: they build their schemas on import.
install_slim_tool_schemas()

session_manager = SessionManager()

class StataClientProxy:
    """Proxy for StataClient that routes calls to a StataSession (via worker process)."""
    def __init__(self, session_id: str = "default"):
        self.session_id = session_id

    def _call_sync(self, method: str, args: dict[str, Any]) -> Any:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        async def _run():
            session = await session_manager.get_or_create_session(self.session_id)
            return await session.call(method, args)

        if loop and loop.is_running():
            # If we're in a thread different from the loop's thread
            # (which is true for UI HTTP handler threads)
            import threading
            if threading.current_thread() != threading.main_thread(): # Simplified check
                future = asyncio.run_coroutine_threadsafe(_run(), loop)
                return future.result()
            else:
                # If we're on the main thread but in a loop, we can't block.
                # This case shouldn't happen for UIChannelManager but might for tests.
                # For tests, we'll try anyio.from_thread.run if available or just run it.
                return anyio.from_thread.run(_run)
        else:
            return asyncio.run(_run())

    def get_dataset_state(self) -> dict[str, Any]:
        return self._call_sync("get_dataset_state", {})
    
    def get_stata_missing_threshold(self) -> float:
        return self._call_sync("get_stata_missing_threshold", {})

    def get_arrow_stream(self, **kwargs) -> bytes:
        return self._call_sync("get_arrow_stream", kwargs)

    def list_variables_rich(self) -> list[dict[str, Any]]:
        return self._call_sync("list_variables_rich", {})

    def compute_view_indices(self, filter_expr: str) -> list[int]:
        return self._call_sync("compute_view_indices", {"filter_expr": filter_expr})

    def validate_filter_expr(self, filter_expr: str):
        return self._call_sync("validate_filter_expr", {"filter_expr": filter_expr})

    def get_page(self, **kwargs):
        return self._call_sync("get_page", kwargs)

client = StataClientProxy()
ui_channel = None
REPO_ROOT = Path(__file__).resolve().parents[2]

def _log_tool_call(tool_name: str, ctx: Context | None = None) -> None:
    request_id = None
    if ctx is not None:
        request_id = getattr(ctx, "request_id", None)
    logger.info("MCP tool call: %s request_id=%s", tool_name, request_id)

def _should_stream_smcl_chunk(text: str, request_id: object | None) -> bool:
    if request_id is None:
        return True
    try:
        payload = json.loads(text)
        if isinstance(payload, dict) and payload.get("event"):
            return True
    except Exception:
        pass
    log_path = _request_log_paths.get(str(request_id))
    if log_path and log_path in _read_log_paths:
        return False
    return True


def _attach_task_id(ctx: Context | None, task_id: str) -> None:
    if ctx is None:
        return
    meta = ctx.request_context.meta
    if meta is None:
        meta = types.RequestParams.Meta()
        ctx.request_context.meta = meta
    try:
        setattr(meta, "task_id", task_id)
    except Exception:
        logger.debug("Unable to attach task_id to request meta", exc_info=True)


def _extract_ctx(args: tuple[object, ...], kwargs: dict[str, object]) -> Context | None:
    ctx = kwargs.get("ctx")
    if isinstance(ctx, Context):
        return ctx
    for arg in args:
        if isinstance(arg, Context):
            return arg
    return None


def log_call(func):
    """Decorator to log tool and resource calls."""
    if inspect.iscoroutinefunction(func):
        @wraps(func)
        async def async_inner(*args, **kwargs):
            ctx = _extract_ctx(args, kwargs)
            _log_tool_call(func.__name__, ctx)
            return await func(*args, **kwargs)
        return async_inner
    else:
        @wraps(func)
        def sync_inner(*args, **kwargs):
            ctx = _extract_ctx(args, kwargs)
            _log_tool_call(func.__name__, ctx)
            return func(*args, **kwargs)
        return sync_inner


@mcp.tool(structured_output=True)
@log_call
async def stata_manage_session(
    action: str,
    session_id: str = "default",
    code: Optional[str] = None,
    since_command: Optional[int] = None,
    include_packages: bool = False,
    as_json: bool = False,
) -> ToolEnvelope | str:
    """Manage Stata sessions (create, stop, list, profile, UI channel, detect).
    
    This tool allows for orchestration of multiple Stata sessions, including their
    lifecycle management and configuration. Sessions are separate Stata processes and
    run in parallel; to run a job beside "default" you need not create one here, just
    call stata_run(session_id="auto").

    Args:
        action: The management action to perform:
            - "create": Initializes a new Stata session.
            - "stop": Terminates an existing Stata session.
            - "list": Returns a JSON list of all active sessions.
            - "set_profile": Executes initialization code for a session.
            - "history_diff": Returns tracked session state changes.
            - "history_stats": Returns retained history window metadata.
            - "get_ui_channel": Retrieves connection details for the UI proxy.
            - "detect": Returns metadata about the Stata installation and environment.
        session_id: Unique identifier for the Stata session (defaults to "default").
        code: Stata code to execute when using the "set_profile" action.
        since_command: Optional command index for "history_diff". If omitted, compares
            to the last diff checkpoint for this session.
        include_packages: If True (for "detect"), lists all user-installed packages.
        
    Returns:
        A JSON string containing the status of the action or the requested data.
    """
    _log_tool_call("stata_manage_session")
    if action == "create":
        await session_manager.get_or_create_session(session_id)
        envelope = _build_envelope(
            tool="stata_manage_session",
            success=True,
            session_id=session_id,
            data={"action": action, "status": "created", "session_id": session_id},
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    elif action == "stop":
        await session_manager.stop_session(session_id)
        envelope = _build_envelope(
            tool="stata_manage_session",
            success=True,
            session_id=session_id,
            data={"action": action, "status": "stopped", "session_id": session_id},
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    elif action == "list":
        sessions = session_manager.list_sessions()
        envelope = _build_envelope(
            tool="stata_manage_session",
            success=True,
            session_id=session_id,
            data=SessionListResponse(sessions=sessions).model_dump(),
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    elif action == "set_profile":
        stata_session = await session_manager.get_or_create_session(session_id)
        await stata_session.set_profile(code)
        envelope = _build_envelope(
            tool="stata_manage_session",
            success=True,
            session_id=session_id,
            data={"action": action, "status": "profile_set", "session_id": session_id},
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    elif action == "history_diff":
        stata_session = await session_manager.get_or_create_session(session_id)
        payload = await stata_session.get_session_diff(since_command=since_command)
        payload["session_id"] = session_id
        envelope = _build_envelope(
            tool="stata_manage_session",
            success=True,
            session_id=session_id,
            data=payload,
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    elif action == "history_stats":
        stata_session = await session_manager.get_or_create_session(session_id)
        payload = stata_session.get_history_stats()
        payload["session_id"] = session_id
        envelope = _build_envelope(
            tool="stata_manage_session",
            success=True,
            session_id=session_id,
            data=payload,
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    elif action == "get_ui_channel":
        _ensure_ui_channel()
        if ui_channel is None:
            envelope = _build_envelope(
                tool="stata_manage_session",
                success=False,
                session_id=session_id,
                error=ErrorEnvelope(message="UI channel not initialized"),
            )
            return _envelope_legacy_json(envelope) if as_json else envelope
        info = ui_channel.get_channel()
        envelope = _build_envelope(
            tool="stata_manage_session",
            success=True,
            session_id=session_id,
            data={
                "action": action,
                "baseUrl": info.base_url,
                "token": info.token,
                "expiresAt": info.expires_at,
                "capabilities": ui_channel.capabilities(),
                "sessionId": session_id,
            },
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    elif action == "detect":
        stata_session = await session_manager.get_or_create_session(session_id)
        vars_to_get = ["stata_version", "version", "flavor", "os", "osdtl", "machine_type"]
        info = {}
        for var in vars_to_get:
            res_dict = await stata_session.call(
                "run_command_structured",
                {"code": f"display c({var})", "strip_smcl": True, "options": {"echo": False}},
            )
            res = CommandResponse.model_validate(res_dict)
            if res.success:
                info[var] = res.stdout.strip()
        if include_packages:
            pkg_result_dict = await stata_session.call(
                "run_command_structured",
                {"code": "ado", "strip_smcl": True, "options": {"echo": False}},
            )
            pkg_result = CommandResponse.model_validate(pkg_result_dict)
            info["packages"] = pkg_result.stdout
            # `ado` lists what was net-installed; ask Stata to resolve the
            # commands themselves for what is actually callable.
            probe_dict = await stata_session.call(
                "run_command_structured",
                {
                    "code": _package_probe_code(_package_targets()),
                    "strip_smcl": True,
                    "options": {"echo": False},
                },
            )
            probe_result = CommandResponse.model_validate(probe_dict)
            info["package_summary"] = _package_summary(probe_result.stdout)
        envelope = _build_envelope(
            tool="stata_manage_session",
            success=True,
            session_id=session_id,
            data=info,
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    else:
        envelope = _build_envelope(
            tool="stata_manage_session",
            success=False,
            session_id=session_id,
            error=ErrorEnvelope(message=f"Invalid action: {action}"),
        )
        return _envelope_legacy_json(envelope) if as_json else envelope


@mcp.tool(structured_output=True)
@log_call
async def stata_load_data(
    source: str,
    clear: bool = True,
    as_json: bool = False,
    raw: bool = False,
    strip_smcl: bool = True,
    max_output_lines: int | None = None,
    session_id: str = "default",
    allow_unsafe_paths: bool = False,
) -> ToolEnvelope | str:
    """Loads a dataset into a Stata session.
    
    Supports loading local .dta files or using Stata's built-in 'sysuse' and 'webuse' 
    commands. This tool ensures that the dataset is properly initialized for use 
    in subsequent analysis.
    
    Args:
        source: Path to the dataset file or a valid Stata sysuse/webuse name.
        clear: If True (default), clears any existing data in memory before loading.
        as_json: If True, returns a structured JSON response envelope.
        raw: If True, returns only the raw Stata output or error message.
        strip_smcl: If True, removes Stata SMCL tags from the output for readability.
        max_output_lines: Optional limit on the number of output lines to return.
        session_id: The ID of the Stata session to load data into.
        
    Returns:
        A JSON string (if as_json is True) or raw text containing the result of the load operation.
    """
    _log_tool_call("stata_load_data")
    warnings: list[str] = []
    if _looks_like_path(source) and not source.startswith(("http://", "https://")):
        allowed, reason = _path_is_allowed(source)
        if not allowed and not allow_unsafe_paths:
            envelope = _build_envelope(
                tool="stata_load_data",
                success=False,
                session_id=session_id,
                error=ErrorEnvelope(message=reason or "Path is not allowed."),
                warnings=["Set allow_unsafe_paths=True only when you explicitly trust the path."],
            )
            return envelope if not as_json else _envelope_legacy_json(envelope)
        if not allowed:
            warnings.append(reason or "Path is outside the default allowlist.")
    session = await session_manager.get_or_create_session(session_id)
    result_dict = await session.call(
        "load_data",
        {
            "source": source,
            "strip_smcl": strip_smcl,
            "options": {"clear": clear, "max_output_lines": max_output_lines},
        },
    )
    result = CommandResponse.model_validate(result_dict)
    if raw:
        return result.stdout if result.success else (result.error.message if result.error else result.stdout)
    envelope = _command_result_envelope("stata_load_data", session_id, result)
    envelope.data = {
        **(envelope.data if isinstance(envelope.data, dict) else {}),
        "source": source,
        "clear": clear,
    }
    envelope.warnings.extend(warnings)
    if as_json:
        return _envelope_legacy_json(envelope)
    return envelope


async def _noop_log(_text: str) -> None:
    return

@dataclass
class BackgroundTask:
    task_id: str
    kind: str
    task: asyncio.Task
    created_at: datetime
    session_id: str = "default"
    log_path: Optional[str] = None
    result: Any = None
    error: Optional[str] = None
    error_details: Optional[ErrorEnvelope] = None
    done: bool = False
    progress: task_progress.TaskProgress = field(default_factory=task_progress.TaskProgress)
    # The session object the task actually ran on, for liveness/CPU probes.
    worker_session: Any = None
    # Set once a status call has shown this task finished, so the all-tasks
    # view reports each completion once.
    reported: bool = False
    cancelled: bool = False
    rc: Optional[int] = None
    # Outcome file (see task_store); its appearance signals completion.
    done_file: Optional[str] = None

    @property
    def status(self) -> str:
        if self.done:
            return "cancelled" if self.cancelled else "failed" if self.error else "done"
        return "queued" if _task_queue_state(self) is not None else "running"

    def settle(self) -> None:
        """Mark finished and record the outcome on disk (overriding the worker's).

        The outcome carries the finished envelope, so ``mcp-stata-wait`` and a
        restarted server return the same output a status call here would.
        """
        self.progress.mark_finished()
        self.done = True
        try:
            result = _wire_dict(_finished_task_envelope(self))
        except Exception:
            logger.debug("Could not build the final envelope of %s", self.task_id, exc_info=True)
            result = {}
        task_store.finish(self.done_file, status=self.status, rc=self.rc, error=self.error, result=result)


_background_tasks: Dict[str, BackgroundTask] = {}
_request_log_paths: Dict[str, str] = {}
_read_log_paths: set[str] = set()
_read_log_offsets: Dict[str, int] = {}
_STDOUT_FILTER_INSTALLED = False

def _compact_stored_results(results: dict, include_formatting: bool = False) -> dict:
    """Drop noisy table-formatting macros from stored results by default."""
    if include_formatting:
        return results
    compact: dict[str, dict] = {}
    for cls in ("r", "e", "s"):
        source = results.get(cls, {})
        if not isinstance(source, dict):
            compact[cls] = {}
            continue
        filtered = {
            k: v for k, v in source.items()
            if not (k.startswith("PT_") or k.startswith("put_"))
        }
        compact[cls] = filtered
    return compact


HELP_BUDGET_ENV = "MCP_STATA_HELP_MAX_CHARS"
_DEFAULT_HELP_BUDGET = 4000
HELP_FORMATS = ("brief", "syntax", "options", "examples", "full")


def _help_budget() -> int:
    """Character ceiling for one help payload; ``0`` disables the cap."""
    raw = os.environ.get(HELP_BUDGET_ENV, "").strip()
    if not raw:
        return _DEFAULT_HELP_BUDGET
    try:
        return max(0, int(raw))
    except ValueError:
        return _DEFAULT_HELP_BUDGET


def _split_help_sections(lines: list[str]) -> list[tuple[str, list[str]]]:
    """Split rendered help into ``(heading, body)`` pairs, preamble first.

    The text before the first ``## `` heading is returned under an empty
    heading. ``plain_text=True`` help carries no headings, so the result is a
    single entry and callers fall back to line heuristics.
    """
    sections: list[tuple[str, list[str]]] = [("", [])]
    for line in lines:
        if line.startswith("## "):
            sections.append((line[3:].strip(), [line]))
        else:
            sections[-1][1].append(line)
    return sections


def _help_section_text(sections: list[tuple[str, list[str]]], *prefixes: str) -> str:
    """Join every section whose heading starts with one of *prefixes*."""
    out: list[str] = []
    for heading, body in sections:
        if heading and heading.lower().startswith(prefixes):
            out.extend(body)
    return "\n".join(out).strip()


def _extract_help_format(help_text: str, format: str) -> str:
    """Return a slice of help text sized for the requested mode.

    Stata help pages are large — ``xtreg`` renders to ~43k characters — so every
    mode is capped at :func:`_help_budget`. ``brief`` (the default) keeps the
    syntax and description and names the sections it dropped, so the model can
    ask for a specific one instead of paying for the whole page.
    """
    lines = help_text.splitlines()
    sections = _split_help_sections(lines)
    structured = len(sections) > 1

    if format == "full":
        rendered = help_text
    elif format == "syntax":
        rendered = _help_section_text(sections, "syntax") if structured else ""
        if not rendered:
            explicit = [ln for ln in lines if ln.strip().lower().startswith("syntax")]
            rendered = "\n".join(explicit[:6] or lines[:24]).strip()
    elif format in {"options", "examples"}:
        rendered = _help_section_text(sections, format) if structured else ""
        if not rendered:
            start = next(
                (i for i, ln in enumerate(lines) if format in ln.strip().lower()),
                None,
            )
            if start is None:
                rendered = "\n".join(lines[:40]).strip()
            else:
                rendered = "\n".join(lines[start : start + 120]).strip()
    else:  # "brief" and anything unrecognised
        if not structured:
            rendered = "\n".join(lines[:40]).strip()
        else:
            keep: list[str] = []
            dropped: list[str] = []
            for heading, body in sections:
                if not heading or heading.lower().startswith(("syntax", "description")):
                    keep.extend(body)
                else:
                    dropped.append(heading)
            rendered = "\n".join(keep).strip()
            if dropped:
                rendered += (
                    "\n\n_Omitted sections: "
                    + ", ".join(dropped)
                    + '. Re-request with format="options", "examples", or "full"._'
                )

    budget = _help_budget()
    if not budget:
        return rendered
    return _truncate_text(
        rendered,
        limit=budget,
        hint='Re-request with a narrower format= ("syntax", "options", "examples") or a more specific topic',
    ) or ""


_STDIN_DETACHED = False


def _detach_stdin_from_children() -> None:
    """Keep spawned Stata workers off the stdio transport's stdin pipe.

    ``multiprocessing`` hands every spawned worker the parent's standard
    handles.  On Windows the worker's interpreter start-up seeks fd 0 while
    building ``sys.stdin``; if the server is parked in a synchronous read on
    that same pipe -- which it always is between JSON-RPC messages -- the seek
    blocks inside ``Py_InitializeFromConfig`` until the client happens to send
    the next request.  The worker therefore never reports "ready" and the first
    call on a freshly created session times out.

    Point fd 0 at the null device, so children inherit a harmless handle, and
    serve the transport from a private duplicate.
    """
    global _STDIN_DETACHED
    if _STDIN_DETACHED or os.name != "nt":
        return
    if (os.getenv("MCP_STATA_NO_STDIN_DETACH") or "").strip().lower() in ("1", "true", "yes"):
        return

    import io

    try:
        transport_fd = os.dup(0)
    except OSError as e:
        logger.warning(f"Could not duplicate stdin; workers may start slowly: {e}")
        return

    try:
        encoding = getattr(sys.stdin, "encoding", None) or "utf-8"
        transport_stdin = io.TextIOWrapper(
            io.BufferedReader(io.FileIO(transport_fd, "rb", closefd=True)),
            encoding=encoding,
            errors="replace",
        )
    except Exception as e:
        os.close(transport_fd)
        logger.warning(f"Could not wrap duplicated stdin; workers may start slowly: {e}")
        return

    try:
        devnull_fd = os.open(os.devnull, os.O_RDONLY)
        try:
            os.dup2(devnull_fd, 0)
        finally:
            os.close(devnull_fd)
    except OSError as e:
        transport_stdin.close()
        logger.warning(f"Could not redirect stdin to {os.devnull}; workers may start slowly: {e}")
        return

    sys.stdin = transport_stdin
    _STDIN_DETACHED = True


def _install_stdout_filter() -> None:
    """
    Redirect process stdout to a pipe and forward only JSON-RPC lines to the
    original stdout. Any non-JSON output (e.g., Stata noise) is sent to stderr.
    """
    global _STDOUT_FILTER_INSTALLED
    if _STDOUT_FILTER_INSTALLED:
        return
    _STDOUT_FILTER_INSTALLED = True

    try:
        # Flush any pending output before redirecting.
        try:
            sys.stdout.flush()
        except Exception:
            pass

        original_stdout_fd = os.dup(1)
        read_fd, write_fd = os.pipe()
        os.dup2(write_fd, 1)
        os.close(write_fd)

        def _forward_stdout() -> None:
            buffer = b""
            while True:
                try:
                    chunk = os.read(read_fd, 4096)
                except Exception:
                    break
                if not chunk:
                    break
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    line_with_nl = line + b"\n"
                    stripped = line.lstrip()
                    if stripped:
                        try:
                            payload = json.loads(stripped)
                            if isinstance(payload, dict) and payload.get("jsonrpc"):
                                os.write(original_stdout_fd, line_with_nl)
                            elif isinstance(payload, list) and any(
                                isinstance(item, dict) and item.get("jsonrpc") for item in payload
                            ):
                                os.write(original_stdout_fd, line_with_nl)
                            else:
                                os.write(2, line_with_nl)
                        except Exception:
                            os.write(2, line_with_nl)
            if buffer:
                stripped = buffer.lstrip()
                if stripped:
                    try:
                        payload = json.loads(stripped)
                        if isinstance(payload, dict) and payload.get("jsonrpc"):
                            os.write(original_stdout_fd, buffer)
                        elif isinstance(payload, list) and any(
                            isinstance(item, dict) and item.get("jsonrpc") for item in payload
                        ):
                            os.write(original_stdout_fd, buffer)
                        else:
                            os.write(2, buffer)
                    except Exception:
                        os.write(2, buffer)

            try:
                os.close(read_fd)
            except Exception:
                pass

        t = threading.Thread(target=_forward_stdout, name="mcp-stdout-filter", daemon=True)
        t.start()
    except Exception:
        _STDOUT_FILTER_INSTALLED = False


TASK_WAIT_MAX_ENV = "MCP_STATA_TASK_WAIT_MAX"
_DEFAULT_TASK_WAIT_MAX = 1800.0
AUTO_BACKGROUND_ENV = "MCP_STATA_AUTO_BACKGROUND_AFTER"
_DEFAULT_AUTO_BACKGROUND_AFTER = 60.0


def _env_seconds(name: str, default: float) -> float:
    """Non-negative seconds from *name*; ``0`` means "disabled"."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


def _task_wait_cap() -> float:
    return _env_seconds(TASK_WAIT_MAX_ENV, _DEFAULT_TASK_WAIT_MAX)


def _auto_background_after() -> float:
    return _env_seconds(AUTO_BACKGROUND_ENV, _DEFAULT_AUTO_BACKGROUND_AFTER)


AUTO_SESSION_ID = "auto"
AUTO_SESSION_PREFIX = "auto-"
MAX_AUTO_SESSIONS_ENV = "MCP_STATA_MAX_AUTO_SESSIONS"
_DEFAULT_MAX_AUTO_SESSIONS = 3
# session id -> number of stata_run calls currently holding it.
_auto_claims: Dict[str, int] = {}
# Learned ceiling: set when a new auto session fails to start (e.g. no free
# network-licence seat), so later calls stop trying to create more.
_auto_capacity: Optional[int] = None


def _max_auto_sessions() -> int:
    raw = (os.environ.get(MAX_AUTO_SESSIONS_ENV) or "").strip()
    if not raw:
        return _DEFAULT_MAX_AUTO_SESSIONS
    try:
        return max(1, int(raw))
    except ValueError:
        return _DEFAULT_MAX_AUTO_SESSIONS


def _auto_index(name: str) -> int:
    try:
        return int(name[len(AUTO_SESSION_PREFIX):])
    except ValueError:
        return 1 << 30


def _auto_load(session_id: str) -> int:
    load = _auto_claims.get(session_id, 0)
    worker = session_manager._sessions.get(session_id)
    probe = getattr(worker, "busy_with", None)
    if callable(probe):
        try:
            if probe():
                load += 1
        except Exception:
            pass
    return load


def _claim_auto_session() -> str:
    """Pick the session for a ``session_id="auto"`` run and reserve it.

    Synchronous on purpose: no await between choosing and reserving, so
    concurrent auto runs never pick the same idle session. Prefers an idle
    ``auto-N`` session, then creates one up to the cap, then queues on the
    least loaded. Never uses ``default``: that is the interactive session.
    """
    names = sorted(
        {sid for sid in session_manager._sessions if sid.startswith(AUTO_SESSION_PREFIX)} | set(_auto_claims),
        key=_auto_index,
    )
    idle = [name for name in names if _auto_load(name) == 0]
    cap = _max_auto_sessions() if _auto_capacity is None else min(_max_auto_sessions(), _auto_capacity)
    if idle:
        choice = idle[0]
    elif len(names) < cap or not names:
        used = {_auto_index(name) for name in names}
        index = 1
        while index in used:
            index += 1
        choice = f"{AUTO_SESSION_PREFIX}{index}"
    else:
        choice = min(names, key=lambda name: (_auto_load(name), _auto_index(name)))
    _auto_claims[choice] = _auto_claims.get(choice, 0) + 1
    return choice


def _release_auto_session(session_id: str) -> None:
    remaining = _auto_claims.get(session_id, 0) - 1
    if remaining > 0:
        _auto_claims[session_id] = remaining
    else:
        _auto_claims.pop(session_id, None)


def _auto_fallback(failed: str) -> Optional[str]:
    """After *failed* could not start, the least loaded running auto session."""
    global _auto_capacity
    existing = [
        sid for sid in session_manager._sessions
        if sid.startswith(AUTO_SESSION_PREFIX) and sid != failed
    ]
    if not existing:
        return None
    _auto_capacity = len(existing)
    return min(existing, key=lambda name: (_auto_load(name), _auto_index(name)))


def _busy_session_warning(session_id: str, behind: str) -> str:
    return (
        f"Session '{session_id}' is busy with {behind}; this run waits until it finishes. "
        f"Stata runs one command at a time per session -- use a different session_id "
        f"to run independent jobs in parallel."
    )


def _task_worker(task_info: BackgroundTask) -> tuple[Optional[bool], Optional[int]]:
    """(alive, pid) of the worker a task runs on, when known."""
    worker = task_info.worker_session
    if worker is None:
        return None, None
    try:
        process = getattr(worker, "_process", None)
        alive = bool(process is not None and process.is_alive())
        return alive, getattr(process, "pid", None) or getattr(worker, "pid", None)
    except Exception:
        return None, None


def _task_queue_state(task_info: BackgroundTask) -> Optional[dict[str, Any]]:
    """``{"position", "executing"}`` while the task waits in its worker's queue."""
    if task_info.done or task_info.worker_session is None:
        return None
    probe = getattr(task_info.worker_session, "queue_state", None)
    if not callable(probe):
        return None
    try:
        state = probe(task_info.task_id)
    except Exception:
        return None
    return state if isinstance(state, dict) and state.get("position", 0) > 0 else None


def _describe_request(label: Optional[str]) -> str:
    if label and label in _background_tasks:
        return f"task {label}"
    return f"another request ({label})" if label else "another request"


async def _task_progress_snapshot(task_info: BackgroundTask, status: str) -> dict[str, Any]:
    record = task_info.progress
    queued = _task_queue_state(task_info) if status in {"running", "started", "queued"} else None
    if queued:
        return task_progress.build_snapshot(
            record,
            status="queued",
            worker_alive=_task_worker(task_info)[0],
            queued_behind=_describe_request(queued.get("executing")),
        )
    alive, pid = (None, None) if task_info.done else _task_worker(task_info)
    cpu = None
    if not task_info.done and alive:
        reference = record.last_output_mono or record.exec_started_mono or record.started_mono
        # CPU is only worth a sample once the task has gone quiet: it is what
        # tells a silent long estimation apart from a hung session.
        if time.monotonic() - reference >= task_progress.stall_seconds():
            cpu = await task_progress.sample_cpu_percent(record, pid)
    return task_progress.build_snapshot(record, status=status, worker_alive=alive, cpu_percent=cpu)


def _register_task(task_info: BackgroundTask, max_tasks: int = 100) -> None:
    _background_tasks[task_info.task_id] = task_info
    if len(_background_tasks) <= max_tasks:
        return
    completed = [task for task in _background_tasks.values() if task.done]
    completed.sort(key=lambda item: item.created_at)
    for task in completed[: max(0, len(_background_tasks) - max_tasks)]:
        _background_tasks.pop(task.task_id, None)


def _infer_mime_type(path: str | None, format_hint: str | None = None) -> str | None:
    if format_hint:
        guessed, _ = mimetypes.guess_type(f"artifact.{format_hint}")
        if guessed:
            return guessed
    if path:
        guessed, _ = mimetypes.guess_type(path)
        if guessed:
            return guessed
    return None


def _artifact_from_path(
    path: str | None,
    *,
    kind: str,
    title: str | None = None,
    format_hint: str | None = None,
) -> ArtifactRef | None:
    if not path:
        return None
    return ArtifactRef(
        kind=kind,
        path=path,
        title=title,
        format=format_hint,
        mime_type=_infer_mime_type(path, format_hint),
    )


def _artifact_refs_from_result(result: CommandResponse) -> list[ArtifactRef]:
    refs: list[ArtifactRef] = []
    for item in result.artifacts or []:
        if not isinstance(item, dict):
            continue
        path = item.get("path") or item.get("file_path")
        if not path:
            continue
        refs.append(
            ArtifactRef(
                kind=str(item.get("kind", "artifact")),
                path=str(path),
                title=item.get("title") or item.get("name"),
                format=item.get("format"),
                mime_type=item.get("mime_type") or _infer_mime_type(str(path), item.get("format")),
            )
        )
    return refs


OUTPUT_HINT = (
    "Narrow the output with filter_pattern=, or search the log with "
    "stata_read_log(path=<log path>, query=...)"
)


def _truncate_text(
    text: str | None,
    limit: int = 5000,
    hint: str = "Use stata_read_log for full output",
    head_share: float = 1 / 3,
) -> str | None:
    """Shorten *text* to *limit* characters, keeping both ends.

    A tail-only window can drop the lines that say what ran, so a head is kept
    too; *head_share* sets how much of the budget it gets. *hint* names the
    cheaper way to reach the rest, and differs by caller: command output is
    recoverable from the log, help text is not.
    """
    if not text or len(text) <= limit:
        return text
    head_chars = int(limit * head_share)
    tail_chars = limit - head_chars
    return (
        text[:head_chars]
        + f"\n... [truncated: {len(text)} total characters, showing the first "
        f"{head_chars} and the last {tail_chars}. {hint}] ...\n"
        + text[-tail_chars:]
    )


_STDOUT_LIMIT = 5000
_ECHO_RE = re.compile(r"^(?:\{com\})?\. ")
_ECHO_CONT_RE = re.compile(r"^(?:\{com\})?> ")
_SMCL_TAG_RE = re.compile(r"\{[^{}]*\}")


_TRAILING_PROMPT_RE = re.compile(r"(?:\s*\n\.)?\s*$")


def _trim_prompt(text: str | None) -> str | None:
    """Drop the blank lines and empty `.` prompt every run ends with."""
    return _TRAILING_PROMPT_RE.sub("", text) if text else text


def _drop_silent_echo(text: str) -> str:
    """Drop echoed commands that printed nothing (``global``, ``local``, ``set``, comments).

    In a long run they fill the head of the output with setup and push the
    results out of the window; the log keeps them.
    """
    lines = text.splitlines()
    kept: list[str] = []
    dropped = i = 0
    while i < len(lines):
        if not _ECHO_RE.match(lines[i]):
            kept.append(lines[i])
            i += 1
            continue
        end = i + 1
        while end < len(lines) and _ECHO_CONT_RE.match(lines[end]):
            end += 1
        nxt = end
        while nxt < len(lines) and not _SMCL_TAG_RE.sub("", lines[nxt]).strip():
            nxt += 1
        if nxt < len(lines) and _ECHO_RE.match(lines[nxt]):
            dropped += 1
            i = nxt
        else:
            kept.extend(lines[i:end])
            i = end
    if not dropped:
        return text
    return f"[{dropped} echoed commands that printed nothing omitted; the log has them]\n" + "\n".join(kept)


_RC_LINE_RE = re.compile(r"^r\(\d+\);$")
_ERROR_EXCERPT_LINES = 12


def _error_excerpt(details: str | None) -> str | None:
    """The failing command, its message and ``r(...)``, as plain text.

    The client's error context is raw SMCL that runs from a few lines before
    the error to the end of the log -- the same text the output already holds.
    Keep only the block that failed.
    """
    if not details:
        return details
    lines = [line.rstrip() for line in strip_smcl(details).splitlines() if line.strip()]
    if not lines:
        return None
    end = next((i for i, line in enumerate(lines) if _RC_LINE_RE.match(line.strip())), len(lines) - 1)
    start = next((i for i in range(end, -1, -1) if lines[i].startswith(". ")), 0)
    return "\n".join(lines[max(start, end + 1 - _ERROR_EXCERPT_LINES): end + 1])


def _command_data(result: CommandResponse) -> dict[str, Any]:
    """Each piece of output once.

    Execution paths put the error context in ``stderr`` as well as in
    ``error.details``, and both repeat what ``stdout`` holds; keep ``stderr``
    only when it says something the others do not. Output too long to return
    first loses the echoes of commands that printed nothing, then keeps a short
    head (the echoed command) and spends the rest on the tail, where results
    and errors land.
    """
    stdout = _trim_prompt(result.stdout)
    if stdout and len(stdout) > _STDOUT_LIMIT:
        stdout = _drop_silent_echo(stdout)
    data: dict[str, Any] = {
        "command": result.command,
        "rc": result.rc,
        "stdout": _truncate_text(stdout, limit=_STDOUT_LIMIT, hint=OUTPUT_HINT, head_share=0.2),
    }
    if result.dataset:
        data["dataset"] = result.dataset
    stderr = result.stderr
    duplicate = stderr and (
        (result.error is not None and stderr == result.error.details) or stderr in (result.stdout or "")
    )
    if stderr and not duplicate:
        data["stderr"] = _truncate_text(stderr)
    return data


def _compact_error(error: ErrorEnvelope | None, result: CommandResponse) -> ErrorEnvelope | None:
    if error is None:
        return None
    return error.model_copy(update={
        "details": _error_excerpt(error.details),
        # Already at the top level of the envelope.
        "command": None if error.command == result.command else error.command,
        "log_path": None if error.log_path == result.log_path else error.log_path,
    })


def _build_envelope(
    *,
    tool: str,
    success: bool,
    session_id: str | None = None,
    data: dict[str, Any] | list[Any] | str | None = None,
    error: ErrorEnvelope | None = None,
    artifacts: list[ArtifactRef] | None = None,
    log_path: str | None = None,
    log_offset: int | None = None,
    log_next_offset: int | None = None,
    log_tail: str | None = None,
    warnings: list[str] | None = None,
    next_actions: list[str] | None = None,
) -> ToolEnvelope:
    return ToolEnvelope(
        schema_version=SCHEMA_VERSION,
        tool=tool,
        success=success,
        session_id=session_id,
        data=data,
        error=error,
        artifacts=artifacts or [],
        log=LogRef(path=log_path, offset=log_offset, next_offset=log_next_offset, tail=log_tail)
        if any(x is not None for x in (log_path, log_offset, log_next_offset, log_tail))
        else None,
        warnings=warnings or [],
        next_actions=next_actions or [],
    )


def _envelope_legacy_json(envelope: ToolEnvelope) -> str:
    return envelope.model_dump_json(exclude_none=True)


def _command_result_envelope(tool: str, session_id: str, result: CommandResponse) -> ToolEnvelope:
    data = _command_data(result)
    truncated = data["stdout"] != _trim_prompt(result.stdout)
    return _build_envelope(
        tool=tool,
        success=result.success,
        session_id=session_id,
        data=data,
        error=_compact_error(result.error, result),
        artifacts=_artifact_refs_from_result(result),
        log_path=result.log_path,
        next_actions=[f"Output was truncated. {OUTPUT_HINT}."] if truncated else [],
    )


def _format_command_result(result: CommandResponse, raw: bool, as_json: bool, session_id: str) -> ToolEnvelope | str:
    if raw:
        if result.success:
            return result.log_path or ""
        if result.error:
            msg = result.error.message
            if result.error.rc is not None:
                msg = f"{msg}\nrc={result.error.rc}"
            return msg
        return result.log_path or ""
    
    envelope = _command_result_envelope("stata_run", session_id, result)
    if as_json:
        return _envelope_legacy_json(envelope)
    return envelope


async def _wait_for_log_path(task_info: BackgroundTask) -> None:
    # The log path only appears once the command starts executing. If the
    # session is busy that may be hours away: return as soon as the task is
    # known to be queued instead of blocking the "background" call on it.
    while task_info.log_path is None and not task_info.done:
        if _task_queue_state(task_info) is not None:
            return
        await anyio.sleep(0.01)


async def _notify_task_done(session: object | None, task_info: BackgroundTask, request_id: object | None) -> None:
    if session is None:
        return
    payload = {
        "event": "task_done",
        "task_id": task_info.task_id,
        "status": "done" if task_info.done else "unknown",
        "log_path": task_info.log_path,
        "error": task_info.error,
        "error_details": task_info.error_details.model_dump() if task_info.error_details else None,
    }
    try:
        await session.send_log_message(level="info", data=json.dumps(payload), related_request_id=request_id)
    except Exception:
        return


def _debug_notification(kind: str, payload: object, request_id: object | None = None) -> None:
    try:
        serialized = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    except Exception:
        serialized = str(payload)
    payload_logger.info("MCP notify %s request_id=%s payload=%s", kind, request_id, serialized)


async def _notify_tool_error(ctx: Context | None, tool_name: str, exc: Exception) -> None:
    if ctx is None:
        return
    session = ctx.request_context.session
    if session is None:
        return
    task_id = None
    meta = ctx.request_context.meta
    if meta is not None:
        task_id = getattr(meta, "task_id", None)
    payload = {
        "event": "tool_error",
        "tool": tool_name,
        "error": str(exc),
        "traceback": traceback.format_exc(),
    }
    if task_id is not None:
        payload["task_id"] = task_id
    try:
        await session.send_log_message(
            level="error",
            data=json.dumps(payload),
            related_request_id=ctx.request_id,
        )
    except Exception:
        logger.exception("Failed to emit tool_error notification for %s", tool_name)








def _tail_file(path: str, lines: int) -> str | None:
    """Read the last N lines of a file."""
    if not path or not os.path.exists(path) or lines <= 0:
        return None
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            # Read at most 100kb or enough for requested lines
            read_size = min(size, max(102400, lines * 500))
            f.seek(max(0, size - read_size))
            content = f.read().decode("utf-8", errors="replace")
            split_lines = content.splitlines()
            return "\n".join(split_lines[-lines:])
    except Exception:
        return None

@mcp.tool(structured_output=True)
@log_call
async def stata_task_status(
    task_id: str,
    wait: bool = False,
    timeout: float = 60.0,
    poll_interval: float = 1.0,
    tail_lines: int = 0,
    as_json: bool = False,
) -> ToolEnvelope | str:
    """Status of a background task, or of all of them.

    Every `stata_run(background=True)` task (or auto-backgrounded run) must be
    collected before the turn ends: post-return notifications are not surfaced to
    the model. While a task runs, each call returns only its progress; once it
    finishes, the call returns the command's output, rc and error, once.

    For long jobs, run the `wait_cmd` that stata_run returned as a host background
    command instead: it prints this same result when the task ends.

    Args:
        task_id: The task to query, or "all" for one row per active task plus tasks
            finished since the last check (each reported once); with wait=True, "all"
            returns as soon as any task finishes.
        wait: Block until the task finishes or `timeout` passes.
        timeout: Seconds to wait, capped at MCP_STATA_TASK_WAIT_MAX (default 1800). Keep it
            below your client's tool-call timeout. status="timeout" means still running.
        poll_interval: Seconds between checks while waiting.
        tail_lines: Lines of the log to include (log.tail); 0 for none.

    Returns:
        data.status: queued, running, timeout (still running), done, failed, cancelled,
        not_found -- or, for a task started by a server process that has since
        restarted, orphaned (its Stata worker is still running it) or
        killed_on_restart. data.progress: elapsed_s, lines_done/lines_total/percent
        (do-files), current_command, quiet_for_s and a `state` of running,
        busy_silent (no output but computing), possibly_stuck (no output, idle CPU)
        or worker_dead, plus a one-line summary.
    """
    _log_tool_call("stata_task_status")
    if task_id in {"all", "*"}:
        return await _all_tasks_status(wait=wait, timeout=timeout, poll_interval=poll_interval, as_json=as_json)
    deadline = time.monotonic() + (_capped_wait(timeout) if wait else 0.0)
    while True:
        info = _background_tasks.get(task_id)
        record = None if info is not None else task_store.load(task_id)
        settled = info.done if info is not None else (record or {}).get("status") not in _UNSETTLED
        if settled or time.monotonic() >= deadline:
            break
        await asyncio.sleep(poll_interval)

    if info is not None:
        envelope = await _live_task_envelope(info, timed_out=wait and not info.done, tail_lines=tail_lines)
    else:
        envelope = _persisted_task_envelope(task_id, record, tail_lines=tail_lines)
    return _envelope_legacy_json(envelope) if as_json else envelope


def _capped_wait(timeout: float) -> float:
    # Return at least every `cap` seconds, so a long job reads as a sequence
    # of progress reports rather than one call that never comes back.
    cap = _task_wait_cap()
    return min(timeout, cap) if cap > 0 else timeout


async def _live_task_envelope(info: BackgroundTask, *, timed_out: bool, tail_lines: int) -> ToolEnvelope:
    status = info.status
    progress = await _task_progress_snapshot(info, status)
    data: dict[str, Any] = {
        "task_id": info.task_id,
        "status": "timeout" if timed_out and status == "running" else status,
        "progress": progress,
    }
    tail = _tail_file(info.log_path, tail_lines) if tail_lines > 0 else None
    if not info.done:
        # Polled repeatedly: say only what changed. The task's instructions
        # were given once, when it started.
        advice = task_progress.stall_advice(progress, info.session_id)
        return _build_envelope(
            tool="stata_task_status",
            success=True,
            session_id=info.session_id,
            data=data,
            log_path=info.log_path,
            log_tail=tail,
            next_actions=[advice] if advice else [],
        )

    info.reported = True
    envelope = _finished_task_envelope(info)
    if tail and envelope.log is not None:
        envelope.log.tail = tail
    return envelope


def _finished_task_envelope(info: BackgroundTask) -> ToolEnvelope:
    status = info.status
    data: dict[str, Any] = {
        "task_id": info.task_id,
        "status": status,
        "progress": task_progress.build_snapshot(info.progress, status=status),
        "kind": info.kind,
    }
    result = info.result
    error = info.error_details or (ErrorEnvelope(message=info.error) if info.error else None)
    extras: dict[str, Any] = {}
    if isinstance(result, ToolEnvelope):
        # The command's own envelope, flattened in: one copy of its output.
        if isinstance(result.data, dict):
            data.update(result.data)
        error = result.error or error
        extras = {"artifacts": result.artifacts, "warnings": result.warnings, "next_actions": result.next_actions}
    elif result is not None:
        data["result"] = result
    return _build_envelope(
        tool="stata_task_status",
        success=status == "done",
        session_id=info.session_id,
        data=data,
        error=error,
        log_path=info.log_path,
        **extras,
    )


def _wire_dict(envelope: ToolEnvelope) -> dict[str, Any]:
    """The envelope as it goes over the wire: JSON-safe, empty slots pruned."""
    return prune_envelope(envelope.model_dump(mode="json"))


_UNSETTLED = {"running", "orphaned"}
_PERSISTED_NOTES = {
    "running": (
        "Running under another mcp-stata server process (pid {server_pid}), e.g. another host's; "
        "query it there for the output, or wait here for the outcome."
    ),
    "orphaned": (
        "Started before the server restarted and still running in its Stata worker (pid {worker_pid}). "
        "It cannot be cancelled from here. Wait with wait_cmd (or wait=True), then read the log."
    ),
    "killed_on_restart": (
        "Its Stata worker exited together with the server that started it, before the task finished. "
        "Check the log for how far it got, then rerun it."
    ),
}
_PERSISTED_DONE_NOTE = "Finished while the server that started it was gone; the output is only in the log."


def _persisted_task_envelope(task_id: str, record: Optional[dict[str, Any]], *, tail_lines: int) -> ToolEnvelope:
    """Status of a task known only from disk: started by an earlier server process."""
    if record is None:
        return _build_envelope(
            tool="stata_task_status",
            success=False,
            data=TaskResult(task_id=task_id, status="not_found").model_dump(exclude_none=True),
            error=ErrorEnvelope(message=f"Task {task_id} not found"),
        )
    if record.get("result"):
        # Finished under a server that has since restarted, which recorded
        # the formatted result: return it as that server would have.
        envelope = ToolEnvelope.model_validate(record["result"])
        if tail_lines > 0 and envelope.log is not None:
            envelope.log.tail = _tail_file(envelope.log.path, tail_lines)
        return envelope
    status = record["status"]
    data = {key: record[key] for key in (
        "task_id", "status", "kind", "rc", "command", "created_at", "finished_at",
    ) if record.get(key) is not None}
    if status in _UNSETTLED:
        data["wait_cmd"] = task_wait.command(task_id)
    data["note"] = _PERSISTED_NOTES.get(status, _PERSISTED_DONE_NOTE).format(**record)
    error = None
    if record.get("error") or status == "killed_on_restart":
        error = ErrorEnvelope(message=record.get("error") or "Interrupted by a server restart.", rc=record.get("rc"))
    log_path = record.get("log_path")
    return _build_envelope(
        tool="stata_task_status",
        success=status == "done" or status in _UNSETTLED,
        session_id=record.get("session_id"),
        data=data,
        error=error,
        log_path=log_path,
        # No result was captured, so the log is the only output there is.
        log_tail=_tail_file(log_path, tail_lines or 20),
    )


async def _all_tasks_status(*, wait: bool, timeout: float, poll_interval: float, as_json: bool) -> ToolEnvelope | str:
    deadline = time.monotonic() + (_capped_wait(timeout) if wait else 0.0)
    while time.monotonic() < deadline:
        tasks = _background_tasks.values()
        if any(t.done and not t.reported for t in tasks) or all(t.done for t in tasks):
            break
        await asyncio.sleep(poll_interval)

    rows: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for info in sorted(_background_tasks.values(), key=lambda t: t.created_at.timestamp()):
        if info.done and info.reported:
            continue
        status = info.status
        snapshot = await _task_progress_snapshot(info, status)
        row: dict[str, Any] = {
            "task_id": info.task_id,
            "session_id": info.session_id,
            "kind": info.kind,
            "status": status,
            "summary": snapshot.get("summary"),
        }
        if info.error:
            row["error"] = info.error[:300]
        info.reported = info.done
        counts[status] = counts.get(status, 0) + 1
        rows.append(row)
    for record in task_store.orphaned(set(_background_tasks)):
        rows.append({key: record.get(key) for key in ("task_id", "session_id", "kind", "status", "log_path")})
        counts["orphaned"] = counts.get("orphaned", 0) + 1

    next_actions: list[str] = []
    if counts.get("done") or counts.get("failed"):
        next_actions.append("Fetch a finished task's output with stata_task_status(task_id=<id>).")
    envelope = _build_envelope(
        tool="stata_task_status",
        success=True,
        data={"tasks": rows, "counts": counts},
        next_actions=next_actions,
    )
    return _envelope_legacy_json(envelope) if as_json else envelope


@mcp.tool(structured_output=True)
@log_call
async def stata_control(
    action: str,
    id: str,
    as_json: bool = False,
) -> ToolEnvelope | str:
    """Interrupt a session or cancel a background task.
    
    Allows for immediate control over running operations, either by sending a 
    break signal to an active Stata session or by cancelling a queued background task.
    
    Args:
        action: The control action to perform:
            - "break": Sends a BREAK signal to the specified Stata session.
            - "cancel": Terminates the execution of a background task.
        id: Either the `session_id` (for "break") or the `task_id` (for "cancel").
        
    Returns:
        A JSON string indicating the result of the control operation.
    """
    _log_tool_call("stata_control")
    if action == "break":
        try:
            session = session_manager.get_session(id)
            await session.send_break()
            envelope = _build_envelope(
                tool="stata_control",
                success=True,
                session_id=id,
                data={"status": "break_sent", "session_id": id},
            )
            return _envelope_legacy_json(envelope) if as_json else envelope
        except Exception as e:
            envelope = _build_envelope(
                tool="stata_control",
                success=False,
                session_id=id,
                error=ErrorEnvelope(message=str(e)),
            )
            return _envelope_legacy_json(envelope) if as_json else envelope
    elif action == "cancel":
        task_info = _background_tasks.get(id)
        if task_info is None:
            envelope = _build_envelope(
                tool="stata_control",
                success=False,
                data={"task_id": id, "status": "not_found"},
                error=ErrorEnvelope(message=f"Task {id} not found"),
            )
            return _envelope_legacy_json(envelope) if as_json else envelope
        if task_info.task and not task_info.task.done():
            task_info.task.cancel()
            envelope = _build_envelope(
                tool="stata_control",
                success=True,
                data={"task_id": id, "status": "cancelling"},
                log_path=task_info.log_path,
            )
            return _envelope_legacy_json(envelope) if as_json else envelope
        envelope = _build_envelope(
            tool="stata_control",
            success=True,
            data={"task_id": id, "status": "done", "log_path": task_info.log_path},
            log_path=task_info.log_path,
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    else:
        envelope = _build_envelope(
            tool="stata_control",
            success=False,
            error=ErrorEnvelope(message=f"Invalid action: {action}"),
        )
        return _envelope_legacy_json(envelope) if as_json else envelope


# `clear all` also closes postfiles and file handles; the server's own logs stay open.
_FRESH_RESET = "capture postutil clear\nclear all"


@mcp.tool(structured_output=True)
@log_call
async def stata_run(
    code: str,
    is_file: bool = False,
    background: bool = False,
    ctx: Context | None = None,
    echo: bool = True,
    as_json: bool = False,
    trace: bool = False,
    raw: bool = False,
    max_output_lines: int = None,
    cwd: str | None = None,
    session_id: str = "default",
    strip_smcl: bool = True,
    filter_pattern: Optional[str] = None,
    exclude_pattern: Optional[str] = None,
    read_only: bool = False,
    allow_unsafe_paths: bool = False,
    section: Optional[str] = None,
    echo_includes: bool = False,
    fresh: bool = False,
) -> ToolEnvelope | str:
    """Executes Stata code or a .do file.

    This is the primary tool for interacting with Stata. It supports both
    synchronous execution and background processing for long-running scripts.

    The session keeps its data in memory between calls: load a large dataset once,
    then send short snippets instead of rerunning a whole do-file per specification.

    **Background mode** (`background=True`) returns a `task_id` and a `wait_cmd`
    at once. Run `wait_cmd` as a host background shell command: it blocks without
    polling, then prints the output, rc and error and exits (0 = success), so the
    wait costs no context. Without background commands, collect the task with
    `stata_task_status(task_id=<id>, wait=True)` before the turn ends.

    A synchronous call still running after MCP_STATA_AUTO_BACKGROUND_AFTER seconds
    (default 60; 0 disables) returns early with `auto_backgrounded: true` and a
    `task_id`; follow it exactly as for background mode.

    Do-file debugging: `section` runs one part of a do-file -- `"120-180"` (lines) or
    the text of a `**#` bookmark -- after the file's setup lines (include, global,
    local, cd, set, ...), so an error near the end of a long file can be checked in
    seconds instead of rerunning everything before it.

    Args:
        code: The Stata command string or the absolute path to a .do file.
        is_file: If True, the `code` parameter is treated as a path to a script file.
        background: If True, return at once with task_id and wait_cmd (see above).
        ctx: FastMCP-injected request context for session and notification routing.
        echo: If True, includes the original command in the captured output.
        as_json: If True, returns a structured JSON response envelope.
        trace: If True, enables Stata trace mode for debugging.
        raw: If True, returns only the raw text output or error message.
        max_output_lines: Optional limit for the number of lines returned in synchronous mode.
        cwd: Optional working directory for the Stata process during execution.
        session_id: The ID of the Stata session to use (defaults to "default"). Stata runs
            one command at a time per session. When another job (yours, a subagent's) is
            occupying "default", pass "auto": it runs on an idle worker session (auto-1,
            auto-2, ... up to MCP_STATA_MAX_AUTO_SESSIONS, default 3) in parallel instead of
            queueing. Auto sessions start empty: load data inside the job. The result's
            session_id says which one was used.
        strip_smcl: If True, removes Stata SMCL tags from the output for readability.
        filter_pattern: Regex; return only matching lines. The cheapest way to read results
            out of a long run.
        exclude_pattern: Optional regex to omit matching lines from the output.
        read_only: Refuse commands that modify data or files.
        allow_unsafe_paths: Run files outside the allowed roots (the project, cwd, the
            temp directory and MCP_STATA_ALLOWED_ROOTS).
        section: Do-files only. Run just these lines ("120-180") or this `**#` bookmark,
            after the file's setup lines.
        echo_includes: Do-files only. Echo the contents of `include`d files. Off by default:
            includes run as `quietly include`, so setup files do not flood the output
            (their errors still show).
        fresh: Reset the session first (`clear all`, which also closes postfiles and
            open file handles), so state left by an earlier failed run, such as
            "postfile R already exists", cannot break this one.

    Returns:
        For sync calls: The execution output. Long output keeps a short head and a long
            tail (max 5,000 chars); use filter_pattern or `stata_read_log` for the rest.
        For background calls: `task_id`, `wait_cmd` and the initial status.
    """
    risk = _classify_command_risk(code)
    # Editing data and writing files is what analysis does; flag only what
    # deserves a second look, so the warning still means something.
    notable = [c for c in risk["categories"] if c in _NOTABLE_RISKS]
    warnings = [f"Command risk: {', '.join(notable)}."] if notable else []

    if read_only and risk["categories"]:
        envelope = _build_envelope(
            tool="stata_run",
            success=False,
            session_id=session_id,
            error=ErrorEnvelope(message="read_only=True blocks mutating or unsafe commands."),
            warnings=warnings,
            next_actions=["Retry with read_only=False only if the mutation is intentional."],
        )
        return _envelope_legacy_json(envelope) if as_json else envelope

    path_candidates = [code] if is_file else _extract_quoted_paths(code)
    if path_candidates:
        path_warnings = []
        for candidate in path_candidates:
            allowed, reason = _path_is_allowed(candidate)
            if not allowed and not allow_unsafe_paths:
                envelope = _build_envelope(
                    tool="stata_run",
                    success=False,
                    session_id=session_id,
                    error=ErrorEnvelope(message=f"{reason or 'Path is not allowed.'} ({candidate})"),
                    next_actions=[
                        "If you trust this path, retry with allow_unsafe_paths=True. To allow its directory "
                        "permanently, add it to MCP_STATA_ALLOWED_ROOTS in the server's environment."
                    ],
                )
                return _envelope_legacy_json(envelope) if as_json else envelope
            if not allowed:
                path_warnings.append(reason or "Path is outside the default allowlist.")
        warnings.extend(path_warnings)

    prepared: Optional[dofile.PreparedDoFile] = None
    try:
        if is_file:
            prepared = dofile.prepare(code, cwd=cwd, section=section, echo_includes=echo_includes)
        elif section:
            raise ValueError("section= applies to do-files only (is_file=True).")
    except ValueError as exc:
        envelope = _build_envelope(
            tool="stata_run", success=False, session_id=session_id, error=ErrorEnvelope(message=str(exc)),
        )
        return _envelope_legacy_json(envelope) if as_json else envelope

    claim: dict[str, str] = {}
    if session_id == AUTO_SESSION_ID:
        session_id = _claim_auto_session()
        claim["sid"] = session_id

    def _release_claim() -> None:
        held = claim.pop("sid", None)
        if held:
            _release_auto_session(held)

    session = getattr(getattr(ctx, "request_context", None), "session", None) if ctx is not None else None
    request_id = ctx.request_id if ctx is not None else None
    task_id = uuid.uuid4().hex
    _attach_task_id(ctx, task_id)
    
    task_info = BackgroundTask(
        task_id=task_id,
        kind="do_file" if is_file else "command",
        task=None,
        created_at=datetime.now(timezone.utc),
        session_id=session_id,
        done_file=str(task_store.done_path(task_id)),
    )
    task_store.save(
        task_id, session_id=session_id, kind=task_info.kind, command=code[:300], done_file=task_info.done_file,
    )

    async def notify_log(text: str) -> None:
        if session is not None:
            if not _should_stream_smcl_chunk(text, ctx.request_id):
                return
            
            try:
                # Try to see if it's already structured JSON
                parsed = json.loads(text)
                if isinstance(parsed, dict) and "event" in parsed:
                    if background and "task_id" not in parsed:
                        parsed["task_id"] = task_id
                    payload_to_send = json.dumps(parsed)
                else:
                    raise ValueError("Not an event")
            except Exception:
                # Wrap raw output in JSON event if in background or just forward
                if background:
                    payload_to_send = json.dumps({
                        "event": "output",
                        "text": text,
                        "task_id": task_id
                    }, ensure_ascii=False)
                else:
                    payload_to_send = text

            _debug_notification("logMessage", payload_to_send, ctx.request_id)
            try:
                await session.send_log_message(level="info", data=payload_to_send, related_request_id=ctx.request_id)
            except Exception as e:
                logger.warning("Failed to send logMessage notification: %s", e)

        try:
            payload = json.loads(text)
            if isinstance(payload, dict) and payload.get("event") == "log_path":
                task_info.log_path = payload.get("path")
                task_store.save(task_id, log_path=task_info.log_path)
                if ctx.request_id is not None and task_info.log_path:
                    _request_log_paths[str(ctx.request_id)] = task_info.log_path
        except Exception:
            pass

    progress_token = None
    if ctx is not None and getattr(ctx, "request_context", None) is not None and getattr(ctx.request_context, "meta", None) is not None:
        progress_token = getattr(ctx.request_context.meta, "progressToken", None)

    async def notify_progress(progress: float, total: float | None, message: str | None) -> None:
        if session is None or progress_token is None:
            return
        await session.send_progress_notification(
            progress_token=progress_token,
            progress=progress,
            total=total,
            message=message,
            related_request_id=ctx.request_id,
        )

    # Always observe the worker's streams, whether or not the client asked for
    # notifications: the record behind stata_task_status is built from them.
    async def tracked_log(text: str) -> None:
        task_info.progress.observe_chunk(text)
        if session is not None:
            await notify_log(text)

    async def tracked_progress(progress: float, total: float | None, message: str | None) -> None:
        task_info.progress.observe_progress(progress, total, message)
        try:
            await notify_progress(progress, total, message)
        except Exception as e:
            logger.debug("Failed to forward progress notification: %s", e)

    async def _open_session():
        nonlocal session_id
        try:
            return await session_manager.get_or_create_session(session_id)
        except Exception as exc:
            fallback = _auto_fallback(session_id) if claim else None
            if fallback is None:
                raise
            warnings.append(
                f"Stata session {session_id} could not start ({exc}); ran on {fallback} instead. "
                f"No further sessions will be created automatically."
            )
            _release_claim()
            _auto_claims[fallback] = _auto_claims.get(fallback, 0) + 1
            claim["sid"] = fallback
            session_id = fallback
            task_info.session_id = fallback
            return await session_manager.get_or_create_session(session_id)

    async def _run_logic() -> CommandResponse:
        try:
            return await _run_logic_inner()
        finally:
            _release_claim()
            if prepared is not None:
                prepared.cleanup()

    async def _run_logic_inner() -> CommandResponse:
        stata_session = await _open_session()
        task_info.worker_session = stata_session
        task_store.save(task_id, session_id=session_id, worker_pid=_task_worker(task_info)[1])
        if fresh:
            await stata_session.call("run_command", {"code": _FRESH_RESET, "options": {"echo": False}})
        method = "run_do_file" if is_file else "run_command"
        params = {
            "path" if is_file else "code": prepared.path if prepared is not None else code,
            "done_file": task_info.done_file,
            "strip_smcl": strip_smcl,
            "filter_pattern": filter_pattern,
            "exclude_pattern": exclude_pattern,
            "options": {
                "echo": echo,
                "trace": trace,
                "max_output_lines": max_output_lines,
                "cwd": cwd,
                "emit_graph_ready": True,
                "graph_ready_task_id": task_id if background else request_id,
                "graph_ready_format": "svg",
            }
        }
        
        result_dict = await stata_session.call(
            method,
            params,
            notify_log=tracked_log,
            notify_progress=tracked_progress,
            label=task_id,
        )
        response = CommandResponse.model_validate(result_dict)
        return prepared.restore(response) if prepared is not None else response

    async def _run_task(running: "asyncio.Future[CommandResponse] | None" = None) -> None:
        try:
            result = await (running if running is not None else _run_logic())
            task_info.rc = result.rc
            if not task_info.log_path and result.log_path:
                task_info.log_path = result.log_path
            if result.error:
                task_info.error = result.error.message
                task_info.error_details = result.error
            task_info.result = _format_command_result(result, raw=raw, as_json=False, session_id=session_id)
            if isinstance(task_info.result, ToolEnvelope):
                task_info.result.warnings.extend(warnings)
            _ensure_ui_channel()
            if ui_channel:
                ui_channel.notify_potential_dataset_change(session_id)
        except asyncio.CancelledError:
            task_info.error = "Operation cancelled"
            task_info.cancelled = True
            raise
        except Exception as exc:
            task_info.error = str(exc)
        finally:
            task_info.settle()
            if background or running is not None:
                await _notify_task_done(session, task_info, request_id)

    def _finalize_if_never_started(wrapper: "asyncio.Task[None]", running: "asyncio.Future | None" = None) -> None:
        # A task cancelled before its first step never enters _run_task's
        # try/finally: nothing marks it done and nothing stops the Stata call.
        _release_claim()
        if task_info.done:
            return
        if running is not None and not running.done():
            running.cancel()
        if wrapper.cancelled() and not task_info.error:
            task_info.error = "Operation cancelled"
            task_info.cancelled = True
        task_info.settle()

    if background:
        if session is None:
            # Fallback if no session/context available for background task tracking
            # but usually background tools are called via MCP
            await _run_task()
            task_info.task = None
        else:
            task_info.task = asyncio.create_task(_run_task())
            task_info.task.add_done_callback(_finalize_if_never_started)
        _register_task(task_info)
        await _wait_for_log_path(task_info)
        queued = _task_queue_state(task_info)
        submit_data = {"task_id": task_id, "status": "queued" if queued else "started", "wait_cmd": task_wait.command(task_id)}
        if queued:
            submit_data["queued_behind"] = _describe_request(queued.get("executing"))
            warnings = warnings + [_busy_session_warning(session_id, submit_data["queued_behind"])]
        envelope = _build_envelope(
            tool="stata_run",
            success=True,
            session_id=session_id,
            data=submit_data,
            log_path=task_info.log_path,
            warnings=warnings,
            next_actions=_follow_up_actions(task_id),
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    else:
        # Sync execution. A long run is promoted to a background task after
        # MCP_STATA_AUTO_BACKGROUND_AFTER seconds, so the caller gets a task_id
        # and live progress instead of an opaque call that never returns.
        running = asyncio.ensure_future(_run_logic())
        # Cancelled before its first step, _run_logic's finally never runs.
        running.add_done_callback(lambda _t: _release_claim())
        budget = _auto_background_after()
        try:
            await asyncio.wait({running}, timeout=budget if budget > 0 else None)
        except BaseException:
            # The request itself was cancelled: take the Stata command down
            # with it, as a direct await used to.
            running.cancel()
            try:
                await running
            except BaseException:
                pass
            raise
        if not running.done():
            task_info.task = asyncio.create_task(_run_task(running))
            task_info.task.add_done_callback(lambda t: _finalize_if_never_started(t, running))
            _register_task(task_info)
            snapshot = await _task_progress_snapshot(task_info, "running")
            if snapshot.get("state") == "queued":
                warnings = warnings + [_busy_session_warning(session_id, snapshot.get("queued_behind", "another request"))]
            envelope = _build_envelope(
                tool="stata_run",
                success=True,
                session_id=session_id,
                data={
                    "task_id": task_id,
                    "status": "started",
                    "auto_backgrounded": True,
                    "wait_cmd": task_wait.command(task_id),
                    "progress": snapshot,
                },
                log_path=task_info.log_path,
                warnings=warnings + [
                    f"Still running after {budget:g}s, so it continues in the background "
                    f"(set {AUTO_BACKGROUND_ENV}=0 to always wait)."
                ],
                next_actions=_follow_up_actions(task_id),
            )
            return _envelope_legacy_json(envelope) if as_json else envelope
        result = running.result()
        _ensure_ui_channel()
        if ui_channel:
            ui_channel.notify_potential_dataset_change(session_id)
        logger.info("stata_run sync result: %s", result)
        formatted = _format_command_result(result, raw=raw, as_json=False, session_id=session_id)
        if not isinstance(formatted, ToolEnvelope):
            return formatted
        formatted.warnings.extend(warnings)
        return _envelope_legacy_json(formatted) if as_json else formatted


_NOTABLE_RISKS = ("destructive", "package-installing", "external-url")


def _follow_up_actions(task_id: str) -> list[str]:
    """How to collect a task: said once, when it starts, not on every poll."""
    return [
        "Run data.wait_cmd as a background shell command: it exits when the task ends and prints "
        "the output, rc and error (exit 0 = success), costing nothing while it waits. Without "
        f"background commands: stata_task_status(task_id='{task_id}', wait=True).",
        f"To stop it: stata_control(action='cancel', id='{task_id}').",
    ]


def _read_log_logic(path: str, offset: int = 0, max_bytes: int = 65536) -> str:
    try:
        if path:
            _read_log_paths.add(path)
        if offset < 0:
            offset = 0
        if path:
            last_offset = _read_log_offsets.get(path, 0)
            if offset < last_offset:
                offset = last_offset
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read(max_bytes)
            next_offset = f.tell()
        if path:
            _read_log_offsets[path] = next_offset
        text = data.decode("utf-8", errors="replace")
        return json.dumps({"path": path, "offset": offset, "next_offset": next_offset, "data": text})
    except FileNotFoundError:
        return json.dumps({"path": path, "offset": offset, "next_offset": offset, "data": ""})
    except Exception as e:
        return json.dumps({"path": path, "offset": offset, "next_offset": offset, "data": f"ERROR: {e}"})


def _find_in_log_logic(
    path: str,
    query: str,
    start_offset: int = 0,
    max_bytes: int = 5_000_000,
    before: int = 2,
    after: int = 2,
    case_sensitive: bool = False,
    regex: bool = False,
    max_matches: int = 50,
) -> str:
    try:
        if start_offset < 0:
            start_offset = 0
        if max_bytes <= 0:
            return json.dumps({
                "path": path, "query": query, "start_offset": start_offset,
                "next_offset": start_offset, "truncated": False, "matches": []
            })
        
        with open(path, "rb") as f:
            f.seek(start_offset)
            data = f.read(max_bytes)
            next_offset = f.tell()
        
        content = data.decode("utf-8", errors="replace")
        lines = content.splitlines()
        
        matches = []
        flags = 0 if case_sensitive else re.IGNORECASE
        
        for i, line in enumerate(lines):
            if regex:
                matched = re.search(query, line, flags)
            else:
                if case_sensitive:
                    matched = query in line
                else:
                    matched = query.lower() in line.lower()
            
            if matched:
                start_idx = max(0, i - before)
                end_idx = min(len(lines), i + after + 1)
                context = lines[start_idx:end_idx]
                matches.append({
                    "line": i + 1,
                    "content": line,
                    "context": context,
                })
                if len(matches) >= max_matches:
                    break
                    
        return json.dumps({
            "path": path,
            "query": query,
            "start_offset": start_offset,
            "next_offset": next_offset,
            "truncated": next_offset < os.path.getsize(path) if os.path.exists(path) else False,
            "matches": matches,
        })
    except Exception as e:
        return json.dumps({
            "path": path, "query": query, "start_offset": start_offset,
            "next_offset": start_offset, "truncated": False, "matches": [],
            "error": f"ERROR: {e}"
        })


@mcp.tool(structured_output=True)
@log_call
def stata_read_log(
    path: Optional[str] = None,
    task_id: Optional[str] = None,
    offset: int = 0,
    max_bytes: int = 262144,
    tail_lines: int = 0,
    query: Optional[str] = None,
    before: int = 2,
    after: int = 2,
    case_sensitive: bool = False,
    regex: bool = False,
    max_matches: int = 50,
    as_json: bool = False,
) -> ToolEnvelope | str:
    """Read or search Stata log files.
    
    Provides low-level access to execution logs. Supports reading specific byte 
    ranges, tailing the end of logs, and searching for patterns with context lines.
    
    Args:
        path: Optional absolute path to the log file on disk.
        task_id: Optional ID of a background task to read the log for (alternative to path).
        offset: Starting byte position for the read operation.
        max_bytes: Maximum number of bytes to read from the log (defaults to 256kb).
        tail_lines: If > 0, returns the last N lines of the log, overriding offset.
        query: Search string or regular expression to find within the log file.
        before: Number of lines before a match to include as context.
        after: Number of lines after a match to include as context.
        case_sensitive: If True, performs a case-sensitive search.
        regex: If True, treats the `query` as a regular expression.
        max_matches: Limit on the number of search results returned.
        
    Returns:
        A JSON string containing the read data, current offset, and any search matches.
    """
    _log_tool_call("stata_read_log")
    logger.info(f"stata_read_log called with path={path}, task_id={task_id}")
    
    if task_id:
        task_info = _background_tasks.get(task_id)
        if not task_info or not task_info.log_path:
            envelope = _build_envelope(
                tool="stata_read_log",
                success=False,
                error=ErrorEnvelope(message=f"Task {task_id} not found or has no log path"),
            )
            return _envelope_legacy_json(envelope) if as_json else envelope
        path = task_info.log_path

    if not path:
        envelope = _build_envelope(
            tool="stata_read_log",
            success=False,
            error=ErrorEnvelope(message="Either path or task_id must be provided"),
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    if query:
        payload = json.loads(_find_in_log_logic(path, query, offset, max_bytes, before, after, case_sensitive, regex, max_matches))
        model = LogReadResult(
            path=payload["path"],
            offset=payload.get("start_offset"),
            next_offset=payload.get("next_offset"),
            query=payload.get("query"),
            truncated=payload.get("truncated"),
            matches=[LogMatch.model_validate(match) for match in payload.get("matches", [])],
            error=payload.get("error"),
        )
        envelope = _build_envelope(
            tool="stata_read_log",
            success=model.error is None,
            data=model.model_dump(),
            error=ErrorEnvelope(message=model.error) if model.error else None,
            log_path=model.path,
            log_offset=model.offset,
            log_next_offset=model.next_offset,
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    elif tail_lines > 0:
        tail = _tail_file(path, tail_lines)
        model = LogReadResult(path=path, data=tail or "")
        envelope = _build_envelope(
            tool="stata_read_log",
            success=True,
            data=model.model_dump(),
            log_path=path,
            log_tail=model.data,
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    else:
        payload = json.loads(_read_log_logic(path, offset, max_bytes))
        model = LogReadResult(
            path=payload["path"],
            offset=payload.get("offset"),
            next_offset=payload.get("next_offset"),
            data=payload.get("data"),
        )
        envelope = _build_envelope(
            tool="stata_read_log",
            success=not model.data.startswith("ERROR:") if model.data else True,
            data=model.model_dump(),
            error=ErrorEnvelope(message=model.data) if model.data and model.data.startswith("ERROR:") else None,
            log_path=path,
            log_offset=model.offset,
            log_next_offset=model.next_offset,
        )
        return _envelope_legacy_json(envelope) if as_json else envelope


def _ensure_ui_channel():
    global ui_channel
    if ui_channel is None:
        try:
            from .ui_http import UIChannelManager
            # Pass the default client proxy. UIChannelManager will create 
            # session-specific proxies as needed.
            ui_channel = UIChannelManager(client)
        except Exception:
            logger.exception("Failed to initialize UI channel")


@mcp.tool(structured_output=True)
@log_call
async def stata_inspect_data(
    action: str,
    query: Optional[str] = None,
    variables: Optional[list[str]] = None,
    start: int = 0,
    count: int = 50,
    include_missing: bool = True,
    compress_numeric: bool = False,
    strip_smcl: bool = True,
    session_id: str = "default",
    path: Optional[str] = None,
    linemax: int = 80,
    indent: int = 4,
    as_json: bool = False,
    legacy_text: bool = False,
) -> ToolEnvelope | str:
    """Inspect the active dataset (describe, codebook, summarize, search, get data) or code (lint).
    
    Comprehensive tool for exploring the structure and content of the current 
    Stata dataset or performing static analysis on Stata code files.
    
    Args:
        action: The inspection action to perform:
            - "describe": Returns dataset structure and variable types.
            - "codebook": Detailed description of a specific variable's contents.
            - "summary": Descriptive statistics (mean, sd, etc.) for variables.
            - "search": Finds variables matching a name or label pattern.
            - "list": Returns a structured list of all variables in the dataset.
            - "get": Retrieves raw data observations from the dataset.
            - "lint": Performs static analysis on a .do or .ado file.
        query: Search term for the "search" action or variable name for "codebook".
        variables: Optional list of variables to include in the "summary" action.
        start: 0-indexed starting observation for the "get" action.
        count: Number of observations to retrieve for the "get" action.
        strip_smcl: If True, removes Stata SMCL tags from text-like outputs.
        session_id: The ID of the Stata session to inspect.
        path: (For "lint") Absolute path to the file to check.
        linemax: (For "lint") Maximum line length (default 80).
        indent: (For "lint") Required indentation size (default 4).
        
    Returns:
        A JSON string or formatted text containing the requested inspection data.
    """
    _log_tool_call("stata_inspect_data")
    session = await session_manager.get_or_create_session(session_id)
    if action == "describe":
        result_dict = await session.call(
            "run_command_structured",
            {"code": "describe", "strip_smcl": strip_smcl, "options": {"echo": True}},
        )
        result = CommandResponse.model_validate(result_dict)
        if legacy_text:
            return result.stdout if result.success else (result.error.message if result.error else "")
        variables_dict = await session.call("list_variables_structured", {})
        variables_resp = VariablesResponse.model_validate(variables_dict)
        envelope = _build_envelope(
            tool="stata_inspect_data",
            success=result.success,
            session_id=session_id,
            data={
                "action": action,
                "rendered": result.stdout,
                "variables": variables_resp.model_dump()["variables"],
            },
            error=result.error,
            log_path=result.log_path,
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    elif action == "codebook":
        result_dict = await session.call(
            "codebook",
            {"variable": query, "strip_smcl": strip_smcl, "options": {}},
        )
        result = CommandResponse.model_validate(result_dict)
        envelope = _command_result_envelope("stata_inspect_data", session_id, result)
        envelope.data = {**(envelope.data if isinstance(envelope.data, dict) else {}), "action": action, "query": query}
        return _envelope_legacy_json(envelope) if as_json else envelope
    elif action == "summary":
        summary_data = await session.call("get_data_summary", {"variables": variables})
        envelope = _build_envelope(
            tool="stata_inspect_data",
            success=True,
            session_id=session_id,
            data={"action": action, "summary": summary_data},
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    elif action == "search":
        variables_dict = await session.call("find_variables", {"query": query})
        variables_resp = VariablesResponse.model_validate(variables_dict)
        envelope = _build_envelope(
            tool="stata_inspect_data",
            success=True,
            session_id=session_id,
            data={"action": action, **variables_resp.model_dump()},
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    elif action == "list":
        variables_dict = await session.call("list_variables_structured", {})
        variables_resp = VariablesResponse.model_validate(variables_dict)
        envelope = _build_envelope(
            tool="stata_inspect_data",
            success=True,
            session_id=session_id,
            data={"action": action, **variables_resp.model_dump()},
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    elif action == "get":
        data = await session.call(
            "get_data",
            {
                "start": start,
                "count": count,
                "variables": variables,
                "include_missing": include_missing,
                "compress_numeric": compress_numeric,
            },
        )
        resp = DataResponse(start=start, count=count, data=data)
        envelope = _build_envelope(
            tool="stata_inspect_data",
            success=True,
            session_id=session_id,
            data={"action": action, **resp.model_dump()},
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    elif action == "lint":
        if not path:
            envelope = _build_envelope(
                tool="stata_inspect_data",
                success=False,
                session_id=session_id,
                error=ErrorEnvelope(message="Path must be provided for lint action"),
            )
            return _envelope_legacy_json(envelope) if as_json else envelope
        linter = StataLinter(linemax=linemax, indent=indent)
        try:
            results = linter.lint_file(path)
            envelope = _build_envelope(
                tool="stata_inspect_data",
                success=True,
                session_id=session_id,
                data={
                    "action": action,
                    "path": path,
                    "violations": results,
                    "count": len(results),
                },
            )
            return _envelope_legacy_json(envelope) if as_json else envelope
        except Exception as e:
            envelope = _build_envelope(
                tool="stata_inspect_data",
                success=False,
                session_id=session_id,
                error=ErrorEnvelope(message=str(e)),
            )
            return _envelope_legacy_json(envelope) if as_json else envelope
    else:
        envelope = _build_envelope(
            tool="stata_inspect_data",
            success=False,
            session_id=session_id,
            error=ErrorEnvelope(message=f"Invalid action: {action}"),
        )
        return _envelope_legacy_json(envelope) if as_json else envelope

@mcp.tool(structured_output=True)
@log_call
async def stata_manage_graphs(
    action: str,
    graph_name: Optional[str] = None,
    format: str = "svg",
    session_id: str = "default",
    as_json: bool = False,
) -> ToolEnvelope | str:
    """Manage Stata graphs (list, export).
    
    Enables interaction with Stata's graph memory, allowing for listing open 
    figures and exporting them to various file formats on disk.
    
    Args:
        action: The graph management action:
            - "list": Returns a JSON list of all graphs currently in memory.
            - "export": Saves a specific graph to a file.
            - "export_all": Exports all graphs in memory to files.
        graph_name: The name of the specific graph to export (used with "export").
        format: The file format for export (svg, pdf, png). Defaults to "svg".
        session_id: The ID of the Stata session to manage graphs from.
        
    Returns:
        A JSON string containing the list of graphs or export confirmation details.
    """
    _log_tool_call("stata_manage_graphs")
    session = await session_manager.get_or_create_session(session_id)
    if action == "list":
        graphs_dict = await session.call("list_graphs", {})
        graphs = GraphListResponse.model_validate(graphs_dict)
        envelope = _build_envelope(
            tool="stata_manage_graphs",
            success=True,
            session_id=session_id,
            data={"action": action, **graphs.model_dump()},
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    elif action == "export":
        try:
            export_path = await session.call("export_graph", {"graph_name": graph_name, "format": format})
            export = GraphExport(
                name=graph_name or "",
                file_path=export_path,
                format=format,
                mime_type=_infer_mime_type(export_path, format),
            )
            artifact = _artifact_from_path(export_path, kind="graph", title=graph_name, format_hint=format)
            envelope = _build_envelope(
                tool="stata_manage_graphs",
                success=True,
                session_id=session_id,
                data={"action": action, "graphs": [export.model_dump()]},
                artifacts=[artifact] if artifact else [],
            )
            return _envelope_legacy_json(envelope) if as_json else envelope
        except Exception as e:
            raise RuntimeError(f"[mcp-stata] Failed to export graph: {e}")
    elif action == "export_all":
        exports_dict = await session.call("export_graphs_all", {})
        exports = GraphExportResponse.model_validate(exports_dict)
        artifact_refs = [
            _artifact_from_path(item.file_path, kind="graph", title=item.name, format_hint=item.format)
            for item in exports.graphs
        ]
        envelope = _build_envelope(
            tool="stata_manage_graphs",
            success=True,
            session_id=session_id,
            data={"action": action, **exports.model_dump(exclude_none=False)},
            artifacts=[item for item in artifact_refs if item is not None],
        )
        return _envelope_legacy_json(envelope) if as_json else envelope
    else:
        envelope = _build_envelope(
            tool="stata_manage_graphs",
            success=False,
            session_id=session_id,
            error=ErrorEnvelope(message=f"Invalid action: {action}"),
        )
        return _envelope_legacy_json(envelope) if as_json else envelope

@mcp.tool(structured_output=True)
@log_call
async def stata_get_results(
    session_id: str = "default",
    include_formatting: bool = False,
    include_matrices: bool = True,
    matrix_max_rows: int = 200,
    matrix_max_cols: int = 200,
    include_mata: bool = False,
    as_json: bool = False,
) -> ToolEnvelope | str:
    """Returns coherent structured result state across r()/e()/s(), with optional MATA snapshot."""
    _log_tool_call("stata_get_results")
    session = await session_manager.get_or_create_session(session_id)
    results = await session.call(
        "get_stored_results",
        {
            "include_matrices": include_matrices,
            "matrix_max_rows": matrix_max_rows,
            "matrix_max_cols": matrix_max_cols,
            "force_fresh": True,
        },
    )
    payload = _compact_stored_results(results, include_formatting=include_formatting)
    if include_mata:
        payload["mata"] = await session.call(
            "get_mata_state",
            {
                "include_values": True,
                "max_objects": 200,
                "matrix_max_rows": matrix_max_rows,
                "matrix_max_cols": matrix_max_cols,
                "max_functions": 200,
            },
        )
    envelope = _build_envelope(
        tool="stata_get_results",
        success=True,
        session_id=session_id,
        data=payload,
    )
    if as_json:
        return _envelope_legacy_json(envelope)
    return envelope

@mcp.tool(structured_output=True)
@log_call
async def stata_get_help(
    topic: str,
    plain_text: bool = False,
    merge_paragraphs: bool = True,
    format: str = "brief",
    session_id: str = "default",
    as_json: bool = False,
    legacy_text: bool = False,
) -> ToolEnvelope | str:
    """Returns help for a Stata command.

    Args:
        topic: The command or topic to get help for.
        format: How much of the page to return. "brief" (default) is syntax plus
            description and lists the sections it omitted; "syntax", "options" and
            "examples" return one section; "full" returns the whole page. Every mode
            is capped at 4,000 characters — a full page can exceed 40,000, so start
            with "brief" and re-request a section only when you need it.
        plain_text: If True, returns plain text instead of Markdown.
        merge_paragraphs: If True, merges fixed-width split paragraphs.
        session_id: The ID of the Stata session.
    """
    _log_tool_call("stata_get_help")
    session = await session_manager.get_or_create_session(session_id)
    help_text = await session.call(
        "get_help",
        {"topic": topic, "plain_text": plain_text, "merge_paragraphs": merge_paragraphs},
    )
    rendered = _extract_help_format(help_text, format=format)
    if legacy_text:
        return rendered
    envelope = _build_envelope(
        tool="stata_get_help",
        success=True,
        session_id=session_id,
        data={
            "topic": topic,
            "format": format,
            "plain_text": plain_text,
            "rendered": rendered,
        },
    )
    return _envelope_legacy_json(envelope) if as_json else envelope


def _project_manifest_data() -> dict[str, Any]:
    supported_agents = sorted({agent for item in SKILLS for agent in item.get("supported_agents", [])})
    return {
        "name": "mcp-stata",
        "server_version": SERVER_VERSION,
        "repo_root": str(REPO_ROOT),
        "skills_count": len(SKILLS),
        "skills": [
            {
                "id": item["id"],
                "description": item["description"],
                "invocation_type": item["invocation_type"],
            }
            for item in SKILLS
        ],
        "supported_agents": supported_agents,
    }


def _read_reference_text(topic: str) -> str:
    content = CHECKLISTS.get(topic)
    if content is None:
        raise ValueError(f"Unknown checklist topic: {topic}")
    return content


def _allowed_path_roots() -> list[Path]:
    roots = {
        REPO_ROOT.resolve(),
        Path.cwd().resolve(),
        Path(tempfile.gettempdir()).resolve(),
        (Path.home() / ".mcp-stata" / "temp").resolve(),
    }
    env_roots = os.getenv("MCP_STATA_ALLOWED_ROOTS", "")
    for raw in [item.strip() for item in env_roots.split(os.pathsep) if item.strip()]:
        try:
            roots.add(Path(raw).expanduser().resolve())
        except Exception:
            continue
    return sorted(roots)


def _path_is_allowed(path_str: str) -> tuple[bool, str | None]:
    try:
        path = Path(path_str).expanduser().resolve()
    except Exception:
        return False, "Could not resolve the requested path."

    deny_markers = (
        ".ssh",
        ".aws",
        ".config/gcloud",
        ".gnupg",
        ".netrc",
        "id_rsa",
        "id_ed25519",
    )
    posix = path.as_posix()
    for marker in deny_markers:
        if marker in posix:
            return False, f"Path falls under a protected directory or credential pattern: {marker}"

    for root in _allowed_path_roots():
        try:
            path.relative_to(root)
            return True, None
        except ValueError:
            continue
    return False, "Path is outside the allowed project and temp roots."


def _looks_like_path(value: str) -> bool:
    return value.endswith(".dta") or value.endswith(".do") or "/" in value or value.startswith("~")


def _extract_quoted_paths(code: str) -> list[str]:
    candidates = []
    for match in re.finditer(r'"([^"]+)"', code):
        value = match.group(1)
        if _looks_like_path(value):
            candidates.append(value)
    return candidates


def _classify_command_risk(code: str) -> dict[str, Any]:
    lowered = code.lower()
    categories = []
    if re.search(r"\b(clear all|erase|shell|!|copy\b.*\breplace\b|save\b.*\breplace\b)\b", lowered):
        categories.append("destructive")
    if re.search(r"\b(ssc install|net install)\b", lowered):
        categories.append("package-installing")
    if re.search(r"\b(save|graph export|log using|copy |file open|postfile)\b", lowered):
        categories.append("file-writing")
    if re.search(r"\b(drop|replace |rename |merge |append |collapse |contract |reshape |expand |gen |egen |encode |decode )\b", lowered):
        categories.append("data-mutating")
    if re.search(r"https?://", lowered):
        categories.append("external-url")
    risk_level = "read-only" if not categories else categories[0]
    return {"risk_level": risk_level, "categories": categories}


EXTRA_PACKAGES_ENV = "MCP_STATA_EXTRA_PACKAGES"

_DEFAULT_PACKAGE_TARGETS = (
    "reghdfe",
    "ivreghdfe",
    "estout",
    "outreg2",
    "coefplot",
    "gtools",
    "ftools",
    "boottest",
    "rdrobust",
    "csdid",
    "eventstudyinteract",
    "ppmlhdfe",
)

_PACKAGE_PROBE_TAG = "mcp_pkg:"
_PACKAGE_PROBE_RE = re.compile(rf"{_PACKAGE_PROBE_TAG}(\w+)=([01])")
# Names are interpolated into Stata code, so accept plain identifiers only.
_PACKAGE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _package_targets() -> list[str]:
    """Commands to probe: the built-in list plus ``MCP_STATA_EXTRA_PACKAGES``."""
    targets = list(_DEFAULT_PACKAGE_TARGETS)
    for name in re.split(r"[,;\s]+", os.environ.get(EXTRA_PACKAGES_ENV, "")):
        if name and name not in targets and _PACKAGE_NAME_RE.match(name):
            targets.append(name)
    return targets


def _package_probe_code(targets: list[str]) -> str:
    """Stata code printing ``mcp_pkg:<name>=<0|1>`` for each target command."""
    return (
        f"foreach __mcp_pkg in {' '.join(targets)} {{\n"
        "    capture which `__mcp_pkg'\n"
        "    local __mcp_rc = _rc\n"
        f"    display \"{_PACKAGE_PROBE_TAG}`__mcp_pkg'=\" (`__mcp_rc' == 0)\n"
        "}\n"
    )


def _package_summary(probe_output: str | None) -> dict[str, bool]:
    """Map each probed command to whether Stata can resolve it.

    Detection asks Stata to resolve the command (``capture which``) rather than
    grepping ``ado dir``. ``ado dir`` reports only packages holding an entry in
    an ado directory's ``stata.trk``, so a package whose files are installed but
    whose tracking entry is absent — copied in by hand, installed while PLUS
    pointed elsewhere, or left behind by a reset ``stata.trk`` — reads as
    missing even though every one of its commands runs.
    """
    found = {
        name: flag == "1" for name, flag in _PACKAGE_PROBE_RE.findall(probe_output or "")
    }
    return {name: found.get(name, False) for name in _package_targets()}


async def _list_variables_for_session(session_id: str) -> list[dict[str, Any]]:
    session = await session_manager.get_or_create_session(session_id)
    variables_dict = await session.call("list_variables_structured", {})
    return VariablesResponse.model_validate(variables_dict).model_dump()["variables"]


def _numeric_candidate_names(variables: list[dict[str, Any]], limit: int = 8) -> list[str]:
    numeric = []
    for var in variables:
        vtype = (var.get("type") or "").lower()
        if vtype and not vtype.startswith("str"):
            numeric.append(var["name"])
        if len(numeric) >= limit:
            break
    return numeric


async def _summary_for_variables(session_id: str, variables: list[str]) -> dict[str, Any]:
    session = await session_manager.get_or_create_session(session_id)
    return await session.call("get_data_summary", {"variables": variables})


async def _run_structured_command(
    session_id: str,
    code: str,
    *,
    strip_smcl: bool = True,
    echo: bool = True,
) -> CommandResponse:
    session = await session_manager.get_or_create_session(session_id)
    result_dict = await session.call(
        "run_command_structured",
        {"code": code, "strip_smcl": strip_smcl, "options": {"echo": echo}},
    )
    return CommandResponse.model_validate(result_dict)


async def _estimation_snapshot(session_id: str) -> dict[str, Any]:
    session = await session_manager.get_or_create_session(session_id)
    stored = await session.call(
        "get_stored_results",
        {
            "include_matrices": True,
            "matrix_max_rows": 20,
            "matrix_max_cols": 20,
            "force_fresh": True,
        },
    )
    payload = _compact_stored_results(stored, include_formatting=False)
    e_part = payload.get("e", {}) if isinstance(payload, dict) else {}
    summary = {
        "cmd": e_part.get("cmd"),
        "depvar": e_part.get("depvar"),
        "N": e_part.get("N"),
        "r2": e_part.get("r2"),
        "r2_a": e_part.get("r2_a"),
        "rmse": e_part.get("rmse"),
        "vce": e_part.get("vce"),
        "vcetype": e_part.get("vcetype"),
    }
    matrices = e_part.get("_matrices", {})
    if isinstance(matrices, dict):
        summary["matrices"] = {}
        for name in ("b", "V", "beta"):
            if name in matrices:
                summary["matrices"][name] = matrices[name]
    return summary


async def _recent_session_logs(session_id: str) -> list[dict[str, Any]]:
    items = []
    for task in sorted(_background_tasks.values(), key=lambda item: item.created_at, reverse=True):
        if task.session_id != session_id:
            continue
        items.append(
            {
                "task_id": task.task_id,
                "status": "failed" if task.error else ("done" if task.done else "running"),
                "log_path": task.log_path,
                "created_at": task.created_at.isoformat(),
                "kind": task.kind,
            }
        )
    return items[:20]


@mcp.tool(structured_output=True)
@log_call
async def stata_research_audit(
    session_id: str = "default",
    key_variables: Optional[list[str]] = None,
    candidate_id_vars: Optional[list[str]] = None,
    include_publication_checks: bool = False,
    as_json: bool = False,
) -> ToolEnvelope | str:
    """Run a compact structured dataset audit for empirical research workflows."""
    variables = await _list_variables_for_session(session_id)
    numeric_candidates = key_variables or _numeric_candidate_names(variables)
    summary = await _summary_for_variables(session_id, numeric_candidates) if numeric_candidates else {}
    unlabeled = [var["name"] for var in variables if not var.get("label")]
    string_vars = [var["name"] for var in variables if (var.get("type") or "").startswith("str")]

    id_checks = []
    for var in candidate_id_vars or []:
        result = await _run_structured_command(session_id, f"capture noisily duplicates report {var}", strip_smcl=True)
        id_checks.append(
            {
                "variable": var,
                "success": result.success,
                "rc": result.rc,
                "stdout": _truncate_text(result.stdout, limit=1500),
            }
        )

    warnings = []
    if unlabeled:
        warnings.append(f"{len(unlabeled)} variables are missing labels.")
    if len(string_vars) > max(3, len(variables) // 2):
        warnings.append("The dataset contains many string variables; verify encoded analysis fields.")
    if not candidate_id_vars:
        warnings.append("No candidate identifier variables were supplied for duplicate checks.")

    checklist = [
        "Confirm panel/unit identifiers and duplicate handling.",
        "Review missingness and outlier patterns for core variables.",
        "Verify labels, units, and sample restriction logic before estimation.",
    ]
    if include_publication_checks:
        checklist.append("Review table notes, graph labels, and export formats for paper-readiness.")

    envelope = _build_envelope(
        tool="stata_research_audit",
        success=True,
        session_id=session_id,
        data={
            "variables": variables,
            "summary": summary,
            "unlabeled_variables": unlabeled,
            "candidate_id_checks": id_checks,
            "checklist": checklist,
        },
        warnings=warnings,
        next_actions=[
            "Use stata_data_audit guidance to investigate flagged variables in more detail.",
            "Run stata_publication_check after estimation outputs are ready.",
        ],
    )
    return _envelope_legacy_json(envelope) if as_json else envelope


@mcp.tool(structured_output=True)
@log_call
async def stata_estimation_plan(
    dependent_var: str,
    independent_vars: list[str],
    session_id: str = "default",
    estimator: str = "regress",
    fixed_effects: Optional[list[str]] = None,
    cluster_var: Optional[str] = None,
    controls: Optional[list[str]] = None,
    as_json: bool = False,
) -> ToolEnvelope | str:
    """Build a structured estimation plan and recommended Stata command."""
    variables = await _list_variables_for_session(session_id)
    available = {item["name"] for item in variables}
    requested = [dependent_var, *independent_vars, *(fixed_effects or []), *(controls or [])]
    if cluster_var:
        requested.append(cluster_var)
    missing = sorted({name for name in requested if name not in available})

    rhs = independent_vars + (controls or [])
    if fixed_effects and estimator == "reghdfe":
        command = f"{estimator} {dependent_var} {' '.join(rhs)}, absorb({' '.join(fixed_effects)})"
    else:
        command = f"{estimator} {dependent_var} {' '.join(rhs)}"
        if fixed_effects:
            command += " " + " ".join(f"i.{item}" for item in fixed_effects)
    if cluster_var:
        command += f", vce(cluster {cluster_var})"

    warnings = []
    if missing:
        warnings.append(f"Missing variables in the active dataset: {', '.join(missing)}")
    if estimator == "regress" and fixed_effects and len(fixed_effects) > 1:
        warnings.append("Multiple high-dimensional fixed effects may require reghdfe instead of regress.")
    if not cluster_var:
        warnings.append("No cluster variable supplied; confirm whether robust or clustered SEs are needed.")

    envelope = _build_envelope(
        tool="stata_estimation_plan",
        success=not missing,
        session_id=session_id,
        data={
            "command": command.strip(),
            "dependent_var": dependent_var,
            "independent_vars": independent_vars,
            "controls": controls or [],
            "fixed_effects": fixed_effects or [],
            "cluster_var": cluster_var,
            "missing_variables": missing,
            "preflight_checks": [
                "Verify sample restrictions and missingness for all regressors.",
                "Confirm the intended standard error estimator and cluster level.",
                "Inspect coefficient units and sign expectations before interpreting output.",
            ],
        },
        warnings=warnings,
        next_actions=["Run the returned command with stata_run and then inspect stata_get_results."],
    )
    return _envelope_legacy_json(envelope) if as_json else envelope


@mcp.tool(structured_output=True)
@log_call
async def stata_compare_specs(
    base_command: str,
    alternative_commands: list[str],
    session_id: str = "default",
    as_json: bool = False,
) -> ToolEnvelope | str:
    """Run multiple estimation commands and compare their stored result summaries."""
    commands = [base_command, *alternative_commands]
    comparisons = []
    artifacts: list[ArtifactRef] = []

    for idx, command in enumerate(commands):
        result = await _run_structured_command(session_id, command, strip_smcl=True)
        item = {
            "label": "baseline" if idx == 0 else f"alternative_{idx}",
            "command": command,
            "success": result.success,
            "rc": result.rc,
            "stdout": _truncate_text(result.stdout, limit=1500),
            "log_path": result.log_path,
        }
        if result.success:
            item["results"] = await _estimation_snapshot(session_id)
        else:
            item["error"] = result.error.model_dump() if result.error else None
        comparisons.append(item)
        artifact = _artifact_from_path(result.log_path, kind="log", title=item["label"])
        if artifact:
            artifacts.append(artifact)

    envelope = _build_envelope(
        tool="stata_compare_specs",
        success=all(item["success"] for item in comparisons),
        session_id=session_id,
        data={"comparisons": comparisons},
        artifacts=artifacts,
        warnings=["Review coefficient comparability manually when commands change samples or estimators."],
        next_actions=["Use stata_publication_check on the preferred specification before write-up."],
    )
    return _envelope_legacy_json(envelope) if as_json else envelope


@mcp.tool(structured_output=True)
@log_call
async def stata_publication_check(
    session_id: str = "default",
    graph_names: Optional[list[str]] = None,
    as_json: bool = False,
) -> ToolEnvelope | str:
    """Review active estimation results and graphs for publication readiness."""
    graphs_payload = GraphListResponse.model_validate(
        await (await session_manager.get_or_create_session(session_id)).call("list_graphs", {})
    ).model_dump()
    results_envelope = await stata_get_results(session_id=session_id, include_matrices=False, as_json=False)
    results_data = results_envelope.data if isinstance(results_envelope, ToolEnvelope) else {}

    warnings = []
    if not graphs_payload["graphs"]:
        warnings.append("No graphs are currently in memory.")
    if graph_names:
        present = {item["name"] for item in graphs_payload["graphs"]}
        missing = sorted(set(graph_names) - present)
        if missing:
            warnings.append(f"Requested graphs not in memory: {', '.join(missing)}")
    e_part = results_data.get("e", {}) if isinstance(results_data, dict) else {}
    if not e_part.get("depvar"):
        warnings.append("No active estimation results were found in e().")

    envelope = _build_envelope(
        tool="stata_publication_check",
        success=True,
        session_id=session_id,
        data={
            "stored_results": results_data,
            "graphs": graphs_payload["graphs"],
            "checklist": [
                "Confirm table notes, units, and significance notation.",
                "Check graph titles, axis labels, legends, and export formats.",
                "Document sample restrictions, clustering, and fixed effects in notes.",
            ],
        },
        warnings=warnings,
        next_actions=["Export the final figures with stata_manage_graphs once labels and notes are final."],
    )
    return _envelope_legacy_json(envelope) if as_json else envelope


@mcp.tool(structured_output=True)
@log_call
async def stata_project_reproducibility_report(
    session_id: str = "default",
    project_root: Optional[str] = None,
    as_json: bool = False,
) -> ToolEnvelope | str:
    """Summarize project reproducibility signals, environment state, and recent task history."""
    detect = await stata_manage_session(action="detect", include_packages=True, session_id=session_id, as_json=False)
    sessions = await stata_manage_session(action="list", session_id=session_id, as_json=False)
    manifest = _project_manifest_data()
    logs = await _recent_session_logs(session_id)
    root = str(Path(project_root).resolve()) if project_root else str(REPO_ROOT)

    envelope = _build_envelope(
        tool="stata_project_reproducibility_report",
        success=True,
        session_id=session_id,
        data={
            "project_root": root,
            "manifest": manifest,
            "environment": detect.data if isinstance(detect, ToolEnvelope) else detect,
            "sessions": sessions.data if isinstance(sessions, ToolEnvelope) else sessions,
            "recent_logs": logs,
            "startup_env": {
                "STATA_PATH": os.getenv("STATA_PATH"),
                "MCP_STATA_STARTUP_DO_FILE": os.getenv("MCP_STATA_STARTUP_DO_FILE"),
                "MCP_STATA_TEMP": os.getenv("MCP_STATA_TEMP"),
            },
        },
        next_actions=[
            "Archive this report alongside replication notes before sharing with coauthors.",
            "Run the scored eval suite after major workflow changes.",
        ],
    )
    return _envelope_legacy_json(envelope) if as_json else envelope


@mcp.tool(structured_output=True)
@log_call
async def stata_doctor(
    session_id: str = "default",
    as_json: bool = False,
) -> ToolEnvelope | str:
    """Run a deterministic environment and smoke-test diagnostic for mcp-stata."""
    doctor_session_id = f"{session_id}__doctor"
    await session_manager.get_or_create_session(doctor_session_id)
    checks = []
    artifacts: list[ArtifactRef] = []

    detect = await stata_manage_session(action="detect", include_packages=True, session_id=doctor_session_id, as_json=False)
    checks.append({"name": "detect", "success": isinstance(detect, ToolEnvelope) and detect.success, "data": detect.data if isinstance(detect, ToolEnvelope) else detect})

    basic = await stata_run("display 2+2", session_id=doctor_session_id, strip_smcl=True, as_json=False)
    checks.append({"name": "basic_execution", "success": isinstance(basic, ToolEnvelope) and basic.success, "data": basic.data if isinstance(basic, ToolEnvelope) else basic})
    if isinstance(basic, ToolEnvelope) and basic.log and basic.log.path:
        artifact = _artifact_from_path(basic.log.path, kind="log", title="doctor-basic-execution")
        if artifact:
            artifacts.append(artifact)

    graph = await stata_run(
        "sysuse auto, clear\ntwoway scatter price mpg, name(doctor_graph, replace)",
        session_id=doctor_session_id,
        strip_smcl=True,
        as_json=False,
    )
    graph_list = await stata_manage_graphs(action="list", session_id=doctor_session_id, as_json=False)
    checks.append(
        {
            "name": "graph_pipeline",
            "success": isinstance(graph, ToolEnvelope) and graph.success,
            "graphs": graph_list.data if isinstance(graph_list, ToolEnvelope) else graph_list,
        }
    )

    warnings = []
    if isinstance(detect, ToolEnvelope):
        package_summary = detect.data.get("package_summary", {}) if isinstance(detect.data, dict) else {}
        missing = [name for name, present in package_summary.items() if not present]
        if missing:
            warnings.append(f"Optional research packages not detected: {', '.join(missing[:6])}")

    envelope = _build_envelope(
        tool="stata_doctor",
        success=all(item.get("success", True) for item in checks),
        session_id=doctor_session_id,
        data={
            "session_id": doctor_session_id,
            "checks": checks,
            "allowed_roots": [str(path) for path in _allowed_path_roots()],
        },
        artifacts=artifacts,
        warnings=warnings,
        next_actions=[
            "Use stata_manage_session(action='detect', include_packages=True) to inspect package coverage.",
            "Run stata_project_reproducibility_report for a broader project snapshot.",
        ],
    )
    return _envelope_legacy_json(envelope) if as_json else envelope


@mcp.prompt(name="replicate_result", description="Prompt template for replication and robustness checks.")
def replicate_result_prompt(claim: str, dataset_path: str = "", target_table: str = "") -> str:
    return (
        "Replicate the requested empirical result with mcp-stata.\n"
        f"Claim: {claim}\n"
        f"Dataset: {dataset_path or '[active dataset or supplied path]'}\n"
        f"Target table/figure: {target_table or '[unspecified]'}\n"
        "Establish the baseline, record any sample differences, compare alternative specifications, "
        "and report whether the claim fully replicates, partially matches, or fails."
    )


@mcp.prompt(name="audit_dataset", description="Prompt template for structured dataset audits.")
def audit_dataset_prompt(dataset_context: str = "", focus_variables: str = "") -> str:
    return (
        "Audit the dataset with mcp-stata before estimation.\n"
        f"Context: {dataset_context or '[unspecified]'}\n"
        f"Focus variables: {focus_variables or '[all core analysis variables]'}\n"
        "Check structure, labels, missingness, suspicious values, duplicate identifiers, and documentation readiness."
    )


@mcp.prompt(name="review_table", description="Prompt template for publication-quality table review.")
def review_table_prompt(table_goal: str, specification_notes: str = "") -> str:
    return (
        "Review the table or regression output for publication readiness.\n"
        f"Goal: {table_goal}\n"
        f"Specification notes: {specification_notes or '[none supplied]'}\n"
        "Focus on labels, notes, standard errors, fixed effects disclosure, and whether the output can go into a paper draft."
    )


@mcp.prompt(name="debug_do_file", description="Prompt template for debugging failing Stata code.")
def debug_do_file_prompt(file_path: str, failure_context: str = "") -> str:
    return (
        "Debug the Stata script with mcp-stata.\n"
        f"File: {file_path}\n"
        f"Failure context: {failure_context or '[not provided]'}\n"
        "Reproduce the failure, identify the root cause, inspect the log, and propose the smallest safe fix."
    )


@mcp.prompt(name="design_causal_spec", description="Prompt template for causal design review.")
def design_causal_spec_prompt(research_question: str, design: str = "", treatment: str = "") -> str:
    return (
        "Design or critique the causal specification with mcp-stata.\n"
        f"Research question: {research_question}\n"
        f"Design: {design or '[unspecified]'}\n"
        f"Treatment/outcome: {treatment or '[unspecified]'}\n"
        "Clarify identification, diagnostics, threats to validity, and the right sequence of estimation and robustness checks."
    )


@mcp.prompt(name="prepare_referee_response", description="Prompt template for referee-response reruns.")
def prepare_referee_response_prompt(referee_comment: str, requested_output: str = "") -> str:
    return (
        "Prepare a referee-response workflow with mcp-stata.\n"
        f"Comment: {referee_comment}\n"
        f"Requested output: {requested_output or '[unspecified]'}\n"
        "Plan the reruns, evidence collection, and concise explanation needed to answer the critique defensibly."
    )


@mcp.resource("stata://data/summary")
async def get_summary() -> str:
    """Returns output of summarize."""
    result = await _run_structured_command("default", "summarize", strip_smcl=True, echo=True)
    envelope = _command_result_envelope("resource:data_summary", "default", result)
    return envelope.model_dump_json(exclude_none=True)

@mcp.resource("stata://data/metadata")
async def get_metadata() -> str:
    """Returns output of describe."""
    result = await _run_structured_command("default", "describe", strip_smcl=True, echo=True)
    envelope = _command_result_envelope("resource:data_metadata", "default", result)
    return envelope.model_dump_json(exclude_none=True)

@mcp.resource("stata://graphs/list")
@log_call
async def list_graphs_resource() -> str:
    """Resource wrapper for the graph list."""
    return await stata_manage_graphs(action="list", session_id="default", as_json=True)

@mcp.resource("stata://variables/list")
async def get_variable_list_resource() -> str:
    """Resource wrapper for the variable list."""
    return await stata_inspect_data(action="list", session_id="default", as_json=True)

@mcp.resource("stata://results/stored")
async def get_stored_results_resource() -> str:
    """Returns stored r() and e() results."""
    return await stata_get_results(session_id="default", as_json=True)

@mcp.resource("stata://project/manifest")
async def project_manifest_resource() -> str:
    """Returns project-level metadata for the current mcp-stata installation."""
    return json.dumps(_project_manifest_data())

@mcp.resource("stata://session/{session_id}/state")
async def session_state_resource(session_id: str) -> str:
    """Returns a composite snapshot of the requested session state."""
    history = await stata_manage_session(action="history_stats", session_id=session_id, as_json=False)
    variables = await stata_inspect_data(action="list", session_id=session_id, as_json=False)
    results = await stata_get_results(session_id=session_id, include_matrices=False, as_json=False)
    payload = {
        "session_id": session_id,
        "history": history.data if isinstance(history, ToolEnvelope) else history,
        "variables": variables.data if isinstance(variables, ToolEnvelope) else variables,
        "stored_results": results.data if isinstance(results, ToolEnvelope) else results,
    }
    return json.dumps(payload)

@mcp.resource("stata://session/{session_id}/logs")
async def session_logs_resource(session_id: str) -> str:
    """Returns recent background log references for the requested session."""
    return json.dumps({"session_id": session_id, "logs": await _recent_session_logs(session_id)})

@mcp.resource("stata://session/{session_id}/graphs")
async def session_graphs_resource(session_id: str) -> str:
    """Returns graph metadata for the requested session."""
    return await stata_manage_graphs(action="list", session_id=session_id, as_json=True)

@mcp.resource("stata://research/checklists/{topic}")
async def research_checklist_resource(topic: str) -> str:
    """Returns a packaged checklist or workflow reference for a research topic."""
    return _read_reference_text(topic)

@mcp.resource("stata://evals/report/latest")
async def eval_latest_resource() -> str:
    """Returns the most recent eval report if one has been generated."""
    reports_dir = REPO_ROOT / "plugin" / "evals" / "reports"
    if not reports_dir.exists():
        return json.dumps({"status": "missing", "message": "No eval reports have been generated yet."})
    candidates = sorted(reports_dir.glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not candidates:
        return json.dumps({"status": "missing", "message": "No eval reports have been generated yet."})
    latest = candidates[0]
    return json.dumps({"status": "ok", "path": str(latest), "report": json.loads(latest.read_text(encoding="utf-8"))})

@mcp.resource("stata://skills/list")
async def list_skills_resource() -> str:
    """Returns manifest-backed metadata for packaged mcp-stata skills."""
    skills = []
    for item in SKILLS:
        skills.append(
            {
                "id": item["id"],
                "name": item["name"],
                "description": item["description"],
                "version": item["version"],
                "supported_agents": item["supported_agents"],
                "trigger_text": item["trigger_text"],
                "invocation_type": item["invocation_type"],
                "resource_uri": f"stata://skills/{item['id']}",
            }
        )
    return json.dumps({"skills": skills, "count": len(skills)})

@mcp.resource("stata://skills/{skill_path}")
async def get_skill_content(skill_path: str) -> str:
    """Returns the full Markdown content of a specific packaged skill."""
    if ".." in skill_path or skill_path.startswith("/"):
        raise ValueError("Invalid skill path")
    doc = SKILL_BY_ID.get(skill_path)
    if not doc:
        raise ValueError(f"Skill not found: {skill_path}")
    return doc["content"]


_last_test_results: Dict[str, Any] = {}

@mcp.tool(structured_output=True)
@log_call
async def stata_run_tests(
    path: str,
    session_id: Optional[str] = None,
    parallel: bool = False,
    max_workers: int = 4,
    junit_xml_path: Optional[str] = None
) -> ToolEnvelope:
    """Discover and run all test_*.do files under path.
    
    Args:
        path: Directory path to search for tests.
        session_id: Optional ID of an existing session to run tests in. 
                   If omitted, fresh sessions are used for each test.
        parallel: If True, run tests in parallel using multiple sessions.
        max_workers: Maximum number of parallel workers (default 4).
        junit_xml_path: Optional path to save results in JUnit XML format.
    """
    summary = await statest_runner.run_tests(
        path, 
        session_manager, 
        session_id=session_id,
        parallel=parallel,
        max_workers=max_workers,
        junit_xml_path=junit_xml_path
    )
    _last_test_results[session_id or "default"] = summary.model_dump()
    
    envelope = _build_envelope(
        tool="stata_run_tests",
        success=summary.failed == 0,
        session_id=session_id,
        data=summary.model_dump()
    )
    return envelope

@mcp.tool(structured_output=True)
@log_call
async def stata_run_test(
    path: str,
    session_id: Optional[str] = None
) -> ToolEnvelope:
    """Run a single test_*.do file.
    
    Args:
        path: Path to the test file.
        session_id: Optional ID of an existing session to run the test in.
                   If omitted, a fresh session is used.
    """
    result = await statest_runner.run_test(path, session_manager, existing_session_id=session_id)
    # We also update the 'last results' for this session_id or 'default'
    # but as a single-entry summary
    summary = {
        "path": os.path.dirname(path),
        "total_tests": 1,
        "passed": 1 if result.success else 0,
        "failed": 0 if result.success else 1,
        "results": [result.model_dump()],
        "summary_text": f"Ran 1 test. {'1 passed' if result.success else '1 failed'}."
    }
    _last_test_results[session_id or "default"] = summary

    envelope = _build_envelope(
        tool="stata_run_test",
        success=result.success,
        session_id=session_id,
        data=result.model_dump()
    )
    return envelope

@mcp.tool(structured_output=True)
@log_call
async def stata_discover_tests(path: str) -> ToolEnvelope:
    """List all discoverable test files under path without running them."""
    tests = statest_runner.discover_tests(path)
    envelope = _build_envelope(
        tool="stata_discover_tests",
        success=True,
        data={"path": path, "tests": tests, "count": len(tests)}
    )
    return envelope

@mcp.tool(structured_output=True)
@log_call
async def stata_get_test_results(session_id: str = "default") -> ToolEnvelope:
    """Return full structured results from the last test run for a session."""
    results = _last_test_results.get(session_id)
    if not results:
        envelope = _build_envelope(
            tool="stata_get_test_results",
            success=False,
            session_id=session_id,
            error=ErrorEnvelope(message=f"No test results found for session {session_id}")
        )
        return envelope
    
    envelope = _build_envelope(
        tool="stata_get_test_results",
        success=True,
        session_id=session_id,
        data=results
    )
    return envelope

TOOLSET_ENV = "MCP_STATA_TOOLS"
# Advertised only on request: hosts that defer tool schemas list every name,
# and a long list of tools reads as a long manual to get through first.
_OPTIONAL_TOOLS = {
    "research": (
        "stata_research_audit", "stata_estimation_plan", "stata_compare_specs",
        "stata_publication_check", "stata_project_reproducibility_report",
    ),
    "tests": ("stata_run_tests", "stata_run_test", "stata_discover_tests", "stata_get_test_results"),
}


def _apply_toolset() -> None:
    """Keep the core tools, plus the groups MCP_STATA_TOOLS names ("research", "tests", "all")."""
    wanted = {part.strip().lower() for part in os.environ.get(TOOLSET_ENV, "").split(",")}
    if "all" in wanted:
        return
    for group, names in _OPTIONAL_TOOLS.items():
        if group not in wanted:
            for name in names:
                mcp.remove_tool(name)


def main():
    if "--version" in sys.argv:
        print(SERVER_VERSION)
        return

    # CLI introspection must not bootstrap Stata sessions (slow; breaks packaging smoke tests).
    if "-h" in sys.argv or "--help" in sys.argv:
        import argparse

        parser = argparse.ArgumentParser(
            prog="mcp-stata",
            description="Model Context Protocol server for Stata.",
        )
        parser.parse_args()  # prints help and raises SystemExit on --help / -h

    # Fix for macOS environments where sys.executable might be a shim that calls 'realpath'.
    # On some macOS versions (pre-Monterey) or minimal environments, 'realpath' is missing,
    # causing shims (like those from uv or pyenv) to fail.
    if sys.platform == "darwin":
        try:
            real_py = os.path.realpath(sys.executable)
            if real_py != sys.executable:
                multiprocessing.set_executable(real_py)
        except Exception:
            pass

    # Keep spawned workers off the transport's stdin pipe (see the docstring:
    # on Windows an inherited fd 0 stalls worker start-up).
    _detach_stdin_from_children()

    # Filter non-JSON output off stdout to keep stdio transport clean.
    _install_stdout_filter()

    setup_logging()
    
    # Initialize UI channel with default session proxy logic if needed
    # (Simplified for now, UI might only show default session)
    global ui_channel

    # The default session is started by _warm_default_session, inside the
    # server's own event loop, so the handshake never waits for Stata.
    _apply_toolset()
    mcp.run()

if __name__ == "__main__":
    main()
