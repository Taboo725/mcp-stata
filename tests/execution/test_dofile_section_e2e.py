"""End-to-end: includes stay quiet, one section runs alone, errors come back once."""

from __future__ import annotations

from stdio_harness import Client, run_with_server


def test_quiet_includes_sections_and_compact_errors(tmp_path):
    (tmp_path / "setup.do").write_text("global A 41\nglobal NOISE setup_line_echo\n", encoding="utf-8")
    main = tmp_path / "main.do"
    main.write_text(
        'include "setup.do"\n'
        "**# Slow part\n"
        "sleep 3000\n"
        'display "slow done"\n'
        "**# Check\n"
        'display "answer=" $A + 1\n'
        "use prov using \"nothing.dta\" if !addon\n",
        encoding="utf-8",
    )

    async def body(c: Client):
        res = await c.call("stata_run", code=str(main), is_file=True, section="check", cwd=str(tmp_path))
        out = res["data"]["stdout"]
        assert "answer=42" in out, out
        assert "slow done" not in out  # the section ran alone...
        assert "setup_line_echo" not in out  # ...and its include stayed quiet
        assert "mcp_stata_" not in out and "main.do" in res["data"]["command"]
        assert "lines 5-7 after 1 setup lines" in res["data"]["command"]

        error = res["error"]
        assert res["success"] is False and error["rc"] == 601
        assert error["details"].startswith(". use prov using") and error["details"].endswith("r(601);")
        assert "stderr" not in res["data"] and "{err}" not in error["details"]
        assert "warnings" not in res and "next_actions" not in res  # nothing worth saying

        loud = await c.call("stata_run", code=str(main), is_file=True, section="check", cwd=str(tmp_path),
                            echo_includes=True)
        assert "setup_line_echo" in loud["data"]["stdout"]

    run_with_server(tmp_path, body)
