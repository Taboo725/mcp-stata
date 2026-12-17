"""mcp-stata-wait: block on a task's outcome file, print its result once."""

import os
import subprocess
import sys

import pytest

from mcp_stata import server, task_store, wait


@pytest.fixture(autouse=True)
def task_dir(tmp_path, monkeypatch):
    monkeypatch.setenv(task_store.TASK_DIR_ENV, str(tmp_path))
    return tmp_path


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


FINAL = {
    "tool": "stata_task_status",
    "success": False,
    "session_id": "default",
    "data": {
        "task_id": "t",
        "status": "failed",
        "progress": {"summary": "failed · 7m02s elapsed"},
        "rc": 111,
        "dataset": "census.dta: 4,173,655 obs, 52 vars",
        "stdout": ". regress y x\nvariable x not found",
    },
    "error": {"message": "variable x not found", "rc": 111, "details": ". regress y x\nr(111);"},
    "log": {"path": "C:/tmp/t.smcl"},
}


def test_render_prints_each_piece_once_as_plain_text():
    text = wait.render({"status": "failed", "result": FINAL})
    assert text.splitlines()[0] == "failed · 7m02s elapsed · rc 111 · session default"
    assert "dataset: census.dta: 4,173,655 obs, 52 vars" in text
    assert "error: variable x not found (rc 111)" in text
    assert "r(111);" in text  # details add what stdout lacks
    assert text.endswith("log: C:/tmp/t.smcl")
    assert "\\n" not in text
    error = FINAL["error"]
    stdout_has_details = {**FINAL, "data": {**FINAL["data"], "stdout": error["details"]}}
    assert wait.render({"result": stdout_has_details}).count("r(111);") == 1


def test_final_result_is_returned_at_once():
    task_store.save("t", worker_pid=os.getpid())
    task_store.finish(task_store.done_path("t"), status="failed", rc=111, result=FINAL)
    record = wait.wait_for("t", poll=0.01)
    assert record["result"]["data"]["rc"] == 111


def test_unknown_task_is_none():
    assert wait.wait_for("nope", poll=0.01) is None


def test_worker_outcome_waits_for_a_live_server_then_gives_up():
    # Record owned by this (live) process: the server's final write may follow.
    task_store.save("t", worker_pid=os.getpid())
    task_store.finish(task_store.done_path("t"), status="done", rc=0, overwrite=False)
    record = wait.wait_for("t", poll=0.01, grace=0.1)
    assert record["status"] == "done" and "result" not in record


def test_dead_server_falls_back_to_the_log(task_dir):
    log = task_dir / "t.smcl"
    log.write_text("{com}. display \"survived\"\n{res}survived\n", encoding="utf-8")
    task_store.save("t", worker_pid=_dead_pid(), log_path=str(log))
    record_path = task_dir / "t.json"
    record_path.write_text(
        record_path.read_text(encoding="utf-8").replace(f'"server_pid": {os.getpid()}', f'"server_pid": {_dead_pid()}'),
        encoding="utf-8",
    )
    assert wait.wait_for("t", poll=0.01)["status"] == "killed_on_restart"
    task_store.finish(task_store.done_path("t"), status="done", rc=0, overwrite=False)
    text = wait.render(wait.wait_for("t", poll=0.01))
    assert text.startswith("done · rc 0")
    assert "survived" in text and "{res}" not in text
    assert text.endswith(f"log: {log}")


def test_exit_status(task_dir, capsys):
    task_store.save("ok")
    task_store.finish(task_store.done_path("ok"), status="done", rc=0, result={**FINAL, "data": {"status": "done"}})
    assert wait.main(["ok"]) == 0
    task_store.save("bad")
    task_store.finish(task_store.done_path("bad"), status="failed", rc=111, result=FINAL)
    assert wait.main([str(task_store.done_path("bad"))]) == 1
    assert wait.main(["missing"]) == 2


def test_command_names_the_file_when_the_task_dir_is_not_the_default(task_dir, monkeypatch):
    assert wait.command("abc").endswith(str(task_dir / "abc.done"))
    monkeypatch.delenv(task_store.TASK_DIR_ENV)
    assert wait.command("abc").endswith(" abc")


def test_toolset_keeps_core_tools_unless_asked(monkeypatch):
    removed = []
    monkeypatch.setattr(server.mcp, "remove_tool", removed.append)
    monkeypatch.delenv(server.TOOLSET_ENV, raising=False)
    server._apply_toolset()
    assert set(removed) == {n for names in server._OPTIONAL_TOOLS.values() for n in names}
    assert "stata_run" not in removed

    removed.clear()
    monkeypatch.setenv(server.TOOLSET_ENV, "research")
    server._apply_toolset()
    assert set(removed) == set(server._OPTIONAL_TOOLS["tests"])

    removed.clear()
    monkeypatch.setenv(server.TOOLSET_ENV, "all")
    server._apply_toolset()
    assert removed == []


def test_optional_tool_names_exist():
    registered = {tool.name for tool in server.mcp._tool_manager.list_tools()}
    for names in server._OPTIONAL_TOOLS.values():
        assert set(names) <= registered
