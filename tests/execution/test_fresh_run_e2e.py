"""End-to-end: fresh=True clears state a failed run left behind."""

from __future__ import annotations

from stdio_harness import Client, run_with_server


def test_fresh_clears_leftover_postfile(tmp_path):
    post = str(tmp_path / "r.dta").replace("\\", "/")
    open_post = f'sysuse auto, clear\ntempname R\nglobal R `R\'\npostfile $R x using "{post}", replace'

    async def body(c: Client):
        await c.call("stata_run", code=open_post)
        stale = await c.call("stata_run", code=f'postfile $R x using "{post}", replace')
        assert stale["success"] is False  # the handle from the earlier run is still open

        res = await c.call("stata_run", code=f'postfile $R x using "{post}", replace\npostclose $R\ndisplay "N=" _N',
                           fresh=True)
        assert res["success"] is True, res
        assert "N=0" in res["data"]["stdout"]  # clear all dropped the data too

    run_with_server(tmp_path, body)
