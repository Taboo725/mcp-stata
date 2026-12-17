"""End-to-end: a task's outcome survives the server process that started it."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import time
from contextlib import AsyncExitStack

import anyio
from mcp import ClientSession, StdioServerParameters, stdio_client

from mcp_stata import task_store
from stdio_harness import Client, cli_path, kill_pid


async def _connect(stack: AsyncExitStack, env: dict) -> Client:
    params = StdioServerParameters(command=cli_path(), args=[], cwd=os.getcwd(), env={**os.environ, **env})
    r, w = await stack.enter_async_context(stdio_client(params))
    session = await stack.enter_async_context(ClientSession(r, w))
    await session.initialize()
    return Client(session)


async def _wait_for_record(path, *keys) -> dict:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        record = json.loads(path.read_text(encoding="utf-8"))
        if all(record.get(k) for k in keys):
            return record
        await anyio.sleep(0.2)
    raise AssertionError(f"record never gained {keys}: {record}")


def test_task_outlives_a_killed_server(tmp_path):
    task_dir = tmp_path / "tasks"
    env = {"MCP_STATA_TASK_DIR": str(task_dir), "MCP_STATA_ALLOWED_ROOTS": str(tmp_path)}

    async def main():
        # The Python SDK client kills the server's whole process tree when it
        # closes (a Windows Job Object). Hosts such as Claude Code do not, so
        # the first connection stays open -- with its server dead -- until the
        # end, as a dropped host connection would leave things.
        first = AsyncExitStack()
        try:
            c1 = await _connect(first, env)
            started = await c1.call(
                "stata_run", code='sleep 6000\ndisplay "survived"', background=True, session_id="w",
            )
            task_id = started["data"]["task_id"]
            wait_cmd = started["data"]["wait_cmd"]
            assert wait_cmd.endswith(f"{task_id}.done")
            record = await _wait_for_record(task_dir / f"{task_id}.json", "worker_pid", "log_path")
            kill_pid(record["server_pid"])

            async with AsyncExitStack() as second:
                c2 = await _connect(second, env)
                now = await c2.status(task_id)
                assert now["data"]["status"] == "orphaned", now
                assert any(r["task_id"] == task_id for r in (await c2.status("all"))["data"]["tasks"])

                final = await c2.status(task_id, wait=True, timeout=60, poll_interval=0.2)
                assert final["data"]["status"] == "done", final
                assert final["data"]["rc"] == 0
                assert "survived" in final["log"]["tail"]

            # The waiter reads the same outcome; with no server left to format
            # it, it prints the log's tail.
            waited = subprocess.run(wait_cmd, shell=True, capture_output=True, encoding="utf-8", timeout=60)
            assert waited.returncode == 0, waited
            assert waited.stdout.startswith("done · rc 0") and "survived" in waited.stdout

            # Having finished, the orphaned worker exits instead of holding a licence.
            deadline = time.monotonic() + 15
            while task_store.pid_alive(record["worker_pid"]) and time.monotonic() < deadline:
                await anyio.sleep(0.2)
            assert not task_store.pid_alive(record["worker_pid"])
        finally:
            with contextlib.suppress(BaseException):
                await first.aclose()

    anyio.run(main)
