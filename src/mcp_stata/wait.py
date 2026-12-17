"""``mcp-stata-wait``: block until a background task ends, then print its result.

MCP cannot wake a model when a background task finishes, but most hosts wake
it when a background shell command exits. ``stata_run(background=True)``
therefore returns ``wait_cmd``; the host runs it as a background command, and
this process waits on the task's outcome file (see ``task_store``) and prints
what ``stata_task_status`` would have returned for the finished task. Exit
status: 0 done, 1 failed / cancelled / killed, 2 unknown task.

Deliberately light: it imports neither the server nor Stata, so it starts in
well under a second.
"""

from __future__ import annotations

import argparse
import functools
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Optional

from mcp_stata import task_store

SCRIPT = "mcp-stata-wait"
_POLL_SECONDS = 0.5
# The worker writes the outcome as Stata returns; the server rewrites it with
# the formatted result a moment later. Wait this long for that, if it lives.
_FINAL_GRACE_SECONDS = 30.0
_FALLBACK_TAIL_LINES = 20


def command(task_id: str) -> str:
    """The shell command that waits for *task_id*."""
    if os.environ.get(task_store.TASK_DIR_ENV, "").strip():
        # A shell does not inherit the server's task directory: name the file.
        return f"{_executable()} {_quote(str(task_store.done_path(task_id)))}"
    return f"{_executable()} {task_id}"


@functools.cache
def _executable() -> str:
    if shutil.which(SCRIPT):
        return SCRIPT
    scripts = Path(sys.executable).parent
    for name in (f"{SCRIPT}.exe", SCRIPT):
        if (scripts / name).is_file():
            return _quote(str(scripts / name))
    return f"{_quote(sys.executable)} -m mcp_stata.wait"


def _quote(text: str) -> str:
    return f'"{text}"' if " " in text else text


def wait_for(task_id: str, *, poll: float = _POLL_SECONDS, grace: float = _FINAL_GRACE_SECONDS) -> Optional[dict[str, Any]]:
    """The task's final record, or ``None`` for an unknown task."""
    grace_ends: Optional[float] = None
    while True:
        record = task_store.load(task_id)
        if record is None or "result" in record:
            return record
        if record["status"] not in {"running", "orphaned"}:
            if not task_store.pid_alive(record.get("server_pid")):
                return record
            grace_ends = grace_ends or time.monotonic() + grace
            if time.monotonic() >= grace_ends:
                return record
        time.sleep(poll)


def render(record: dict[str, Any]) -> str:
    """Plain text for a shell: real line breaks, each piece of output once."""
    envelope = record.get("result")
    if not isinstance(envelope, dict):
        return _render_bare(record)
    data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
    progress = data.get("progress") or {}
    header = [progress.get("summary") or data.get("status") or record.get("status")]
    if data.get("rc") is not None:
        header.append(f"rc {data['rc']}")
    if envelope.get("session_id"):
        header.append(f"session {envelope['session_id']}")
    lines = [" · ".join(str(part) for part in header)]
    if data.get("dataset"):
        lines.append(f"dataset: {data['dataset']}")
    shown = ""
    for key in ("stdout", "stderr"):
        if data.get(key):
            shown += str(data[key])
            lines.append(str(data[key]).rstrip())
    lines.extend(_render_error(envelope.get("error"), shown))
    for artifact in envelope.get("artifacts") or []:
        if isinstance(artifact, dict) and artifact.get("path"):
            lines.append(f"artifact: {artifact['path']}")
    for note in [*(envelope.get("warnings") or []), *(envelope.get("next_actions") or [])]:
        lines.append(f"note: {note}")
    log = envelope.get("log") or {}
    if log.get("path"):
        lines.append(f"log: {log['path']}")
    return "\n".join(lines)


def _render_error(error: Any, shown: str) -> list[str]:
    if not isinstance(error, dict) or not error.get("message"):
        return []
    rc = f" (rc {error['rc']})" if error.get("rc") is not None else ""
    lines = [f"error: {error['message']}{rc}"]
    details = str(error.get("details") or "").strip()
    if details and details not in shown:
        lines.append(details)
    return lines


def _render_bare(record: dict[str, Any]) -> str:
    """No formatted result: the server was gone. The log is all there is."""
    header = [record.get("status", "unknown")]
    if record.get("rc") is not None:
        header.append(f"rc {record['rc']}")
    if record.get("session_id"):
        header.append(f"session {record['session_id']}")
    lines = [" · ".join(str(part) for part in header)]
    if record.get("error"):
        lines.append(f"error: {record['error']}")
    log_path = record.get("log_path")
    tail = _log_tail(log_path)
    if tail:
        lines.append(tail)
    if log_path:
        lines.append(f"log: {log_path}")
    return "\n".join(lines)


def _log_tail(path: Optional[str]) -> str:
    if not path:
        return ""
    try:
        raw = Path(path).read_bytes()[-200_000:].decode("utf-8", errors="replace")
    except OSError:
        return ""
    from mcp_stata.smcl.smcl2html import strip_smcl

    lines = [line for line in strip_smcl(raw).splitlines() if line.strip()]
    return "\n".join(lines[-_FALLBACK_TAIL_LINES:])


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog=SCRIPT,
        description="Wait for an mcp-stata background task to finish and print its result.",
    )
    parser.add_argument("task", help="task_id from stata_run(background=True), or the path of its .done file")
    args = parser.parse_args(argv)

    task_id = args.task
    if task_id.endswith(".done"):
        done = Path(task_id)
        os.environ[task_store.TASK_DIR_ENV] = str(done.parent)
        task_id = done.stem

    record = wait_for(task_id)
    if record is None:
        print(f"{SCRIPT}: unknown task {task_id} in {task_store.task_dir()}", file=sys.stderr)
        return 2
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(render(record))
    return 0 if record.get("status") == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
