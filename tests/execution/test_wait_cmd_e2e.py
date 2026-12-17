"""End-to-end: wait_cmd blocks until a background task ends and prints its result."""

from __future__ import annotations

import subprocess

import anyio
import pytest

from stdio_harness import run_with_server

pytestmark = [pytest.mark.requires_stata, pytest.mark.xdist_group("stata_heavy")]


def _wait(cmd: str) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, shell=True, capture_output=True, encoding="utf-8", timeout=120)


def test_wait_cmd_and_dataset_line(tmp_path):
    async def body(c):
        started = await c.call(
            "stata_run", code='sysuse auto, clear\nsleep 1500\ndisplay "marker-" 6*7', background=True,
        )
        assert "done_file" not in started["data"]
        done = await anyio.to_thread.run_sync(_wait, started["data"]["wait_cmd"])
        assert done.returncode == 0, done
        first, *rest = done.stdout.splitlines()
        assert first.startswith("done · ") and "rc 0" in first
        assert "dataset: auto.dta: 74 obs, 12 vars" in rest
        assert "marker-42" in done.stdout
        assert done.stdout.count("marker-42") == 1

        failed = await c.call("stata_run", code="nosuchcommand", background=True)
        out = await anyio.to_thread.run_sync(_wait, failed["data"]["wait_cmd"])
        assert out.returncode == 1, out
        assert "rc 199" in out.stdout.splitlines()[0]
        assert "error: " in out.stdout

        # Same data, same rows: no dataset line. Fewer rows: one again.
        same = await c.call("stata_run", code="generate one = 1")
        assert "dataset" not in same["data"]
        fewer = await c.call("stata_run", code="keep if foreign")
        assert fewer["data"]["dataset"] == "auto.dta: 22 obs, 13 vars"

    run_with_server(tmp_path, body, MCP_STATA_TASK_DIR=str(tmp_path / "tasks"))


def test_core_toolset_by_default(tmp_path):
    async def body(c):
        names = {t.name for t in (await c.session.list_tools()).tools}
        assert "stata_run" in names and "stata_research_audit" not in names
        assert len(names) == 11, sorted(names)

    run_with_server(tmp_path, body)
