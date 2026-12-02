"""Task records on disk: a task's status survives the server that started it."""

import json
import os
import subprocess
import sys

import pytest

from mcp_stata import task_store


def unwrap(result):
    return result.model_dump() if hasattr(result, "model_dump") else json.loads(result)


@pytest.fixture(autouse=True)
def task_dir(tmp_path, monkeypatch):
    monkeypatch.setenv(task_store.TASK_DIR_ENV, str(tmp_path))
    return tmp_path


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _from_previous_server(task_id: str, **fields) -> None:
    task_store.save(task_id, session_id="default", kind="do_file", **fields)
    record = task_store._record_path(task_id)
    data = record.read_text(encoding="utf-8").replace(f'"server_pid": {os.getpid()}', f'"server_pid": {_dead_pid()}')
    record.write_text(data, encoding="utf-8")


def test_outcome_file_wins(task_dir):
    _from_previous_server("t1", worker_pid=_dead_pid())
    task_store.finish(task_store.done_path("t1"), status="done", rc=0)
    assert task_store.load("t1")["status"] == "done"


def test_worker_does_not_overwrite_the_servers_outcome():
    path = task_store.done_path("t2")
    task_store.finish(path, status="cancelled", error="Operation cancelled")
    task_store.finish(path, status="failed", rc=1, overwrite=False)
    assert task_store.load("t2") is None  # no record, outcome alone is not a task
    assert '"cancelled"' in path.read_text(encoding="utf-8")


def test_unfinished_task_is_orphaned_or_killed():
    _from_previous_server("alive", worker_pid=os.getpid())
    _from_previous_server("dead", worker_pid=_dead_pid())
    assert task_store.load("alive")["status"] == "orphaned"
    assert task_store.load("dead")["status"] == "killed_on_restart"
    assert [r["task_id"] for r in task_store.orphaned(set())] == ["alive"]
    assert task_store.orphaned({"alive"}) == []


def test_task_of_another_live_server_is_running_not_orphaned():
    task_store.save("other", worker_pid=os.getpid())
    record = task_store._record_path("other")
    record.write_text(record.read_text(encoding="utf-8").replace(
        f'"server_pid": {os.getpid()}', f'"server_pid": {os.getppid()}'), encoding="utf-8")
    assert task_store.load("other")["status"] == "running"
    assert task_store.orphaned(set()) == []


def test_unknown_task():
    assert task_store.load("nope") is None


@pytest.mark.asyncio
async def test_status_after_restart_reads_the_disk(tmp_path):
    from mcp_stata.server import stata_task_status

    log = tmp_path / "run.log"
    log.write_text("line 1\nresult=42\n", encoding="utf-8")
    _from_previous_server("old1", worker_pid=_dead_pid(), log_path=str(log))
    task_store.finish(task_store.done_path("old1"), status="done", rc=0)

    res = unwrap(await stata_task_status("old1"))
    assert res["success"] is True
    assert res["data"]["status"] == "done"
    assert res["data"]["rc"] == 0
    assert "result=42" in res["log"]["tail"]

    _from_previous_server("old2", worker_pid=_dead_pid())
    res = unwrap(await stata_task_status("old2"))
    assert res["data"]["status"] == "killed_on_restart"
    assert res["success"] is False


@pytest.mark.asyncio
async def test_wait_follows_an_orphan_until_it_finishes():
    import asyncio

    from mcp_stata.server import stata_task_status

    _from_previous_server("orphan", worker_pid=os.getpid())

    async def worker_finishes():
        await asyncio.sleep(0.3)
        task_store.finish(task_store.done_path("orphan"), status="failed", rc=111, error="variable x not found")

    finishing = asyncio.create_task(worker_finishes())
    res = unwrap(await stata_task_status("orphan", wait=True, timeout=5, poll_interval=0.05))
    await finishing
    assert res["data"]["status"] == "failed"
    assert res["error"]["rc"] == 111
