"""On-disk task records, so a task outlives the server process that started it.

The in-memory registry in ``server.py`` dies with the server. Hosts restart MCP
servers -- a dropped connection, a reload -- while a Stata worker carries on
computing, and afterwards ``stata_task_status`` could only answer ``not_found``
for a job that was in fact still running or had finished. Each task therefore
leaves two small files in :func:`task_dir`:

* ``<id>.json`` -- what was started, by which server and worker, logging where.
  Written by the server.
* ``<id>.done`` -- the outcome (status, rc, error). Its appearance *is* the
  completion signal: the worker writes it the moment Stata returns, before
  replying over a pipe that may already be gone. The server then rewrites it
  with ``result``, the finished task's ``stata_task_status`` envelope, and
  alone writes outcomes only it sees (cancellation). ``mcp-stata-wait`` (see
  ``wait.py``) blocks on this file and prints ``result``.

Every function here is best effort: failing to persist a record must never fail
the Stata run it describes.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("mcp_stata.task_store")

TASK_DIR_ENV = "MCP_STATA_TASK_DIR"
_RETENTION_SECONDS = 7 * 24 * 3600
_pruned = False


def task_dir() -> Path:
    raw = (os.environ.get(TASK_DIR_ENV) or "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".mcp-stata" / "tasks"


def done_path(task_id: str) -> Path:
    return task_dir() / f"{task_id}.done"


def _record_path(task_id: str) -> Path:
    return task_dir() / f"{task_id}.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _prune_once() -> None:
    global _pruned
    if _pruned:
        return
    _pruned = True
    cutoff = time.time() - _RETENTION_SECONDS
    try:
        for path in task_dir().iterdir():
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
    except OSError:
        pass


def save(task_id: str, **fields: Any) -> None:
    """Create or extend the record for *task_id*."""
    try:
        _prune_once()
        path = _record_path(task_id)
        record = _read_json(path) or {"task_id": task_id, "server_pid": os.getpid(), "created_at": _now()}
        record.update({k: v for k, v in fields.items() if v is not None})
        _write_json(path, record)
    except Exception as exc:
        logger.debug("Could not save task record %s: %s", task_id, exc)


def finish(path: str | Path | None, *, status: str, rc: Optional[int] = None,
           error: Optional[str] = None, overwrite: bool = True,
           result: Optional[dict[str, Any]] = None) -> None:
    """Write the outcome file.

    The worker passes ``overwrite=False``: whatever the server decided first (a
    cancellation, say) is more informative than the rc of the interrupted run.
    Only the server passes ``result``; its presence marks the outcome final.
    """
    if not path:
        return
    try:
        path = Path(path)
        if not overwrite and path.exists():
            return
        outcome: dict[str, Any] = {
            "status": status,
            "rc": rc,
            "error": (error or None) and str(error)[:500],
            "finished_at": _now(),
        }
        if result is not None:
            outcome["result"] = result
        _write_json(path, outcome)
    except Exception as exc:
        logger.debug("Could not write task outcome %s: %s", path, exc)


def load(task_id: str) -> Optional[dict[str, Any]]:
    """The persisted view of a task this process does not know, or ``None``.

    A task with an outcome file reports that outcome. One without is
    ``running`` while the server that owns it is alive (several hosts can
    share this directory), else ``orphaned`` -- its worker, left behind by a
    dead server, is still running it -- or ``killed_on_restart``: the worker is
    gone and never reported back, so it died with its server.
    """
    record = _read_json(_record_path(task_id))
    if record is None:
        return None
    outcome = _read_json(done_path(task_id))
    if outcome is not None:
        record.update(outcome)
    elif record.get("server_pid") != os.getpid() and pid_alive(record.get("server_pid")):
        record["status"] = "running"
    else:
        record["status"] = "orphaned" if pid_alive(record.get("worker_pid")) else "killed_on_restart"
    return record


def orphaned(known: set[str]) -> list[dict[str, Any]]:
    """Unfinished tasks from earlier server processes whose worker still runs."""
    rows: list[dict[str, Any]] = []
    try:
        paths = list(task_dir().glob("*.json"))
    except OSError:
        return rows
    for path in paths:
        task_id = path.stem
        if task_id in known or done_path(task_id).exists():
            continue
        record = load(task_id)
        if record and record["status"] == "orphaned":
            rows.append(record)
    return rows


def pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True
