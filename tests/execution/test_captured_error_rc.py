"""An error swallowed by ``capture`` must not become the run's return code.

``c(rc)`` is ``_rc``, which only ``capture`` sets, so after a single-line run
it still holds the last captured error even though the run itself succeeded.
"""
import pytest

pytestmark = pytest.mark.requires_stata

CAPTURED = 'sysuse auto, clear\nreg price i.rep78\ncap noi di _b[1.rep78]\ndi "still running"\n'


def test_do_file_with_captured_error_succeeds(client, tmp_path):
    do = tmp_path / "captured.do"
    do.write_text(CAPTURED)

    resp = client.run_do_file(str(do))

    assert resp.rc == 0
    assert resp.success is True
    assert "still running" in (resp.stdout or resp.smcl_output)


@pytest.mark.asyncio
async def test_streamed_do_file_with_captured_error_succeeds(client, tmp_path):
    do = tmp_path / "captured_stream.do"
    do.write_text(CAPTURED)

    async def ignore(_text):
        pass

    resp = await client.run_do_file_streaming(str(do), notify_log=ignore)

    assert resp.rc == 0
    assert resp.success is True


def test_single_captured_command_succeeds(client):
    resp = client.run_command_structured("capture noisily error 111")

    assert resp.rc == 0
    assert resp.success is True


def test_real_do_file_error_still_fails(client, tmp_path):
    do = tmp_path / "fails.do"
    do.write_text('sysuse auto, clear\ncap noi error 198\nerror 111\ndi "unreached"\n')

    resp = client.run_do_file(str(do))

    assert resp.rc == 111
    assert resp.success is False
