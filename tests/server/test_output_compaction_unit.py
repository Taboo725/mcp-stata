"""Each piece of a command's output reaches the model once, and briefly."""

from mcp_stata.fastmcp_text_compact import prune_envelope
from mcp_stata.models import CommandResponse, ErrorEnvelope
from mcp_stata.server import _command_result_envelope, _error_excerpt

# What the client hands back for a failing do-file: raw SMCL context that
# repeats the output and runs past the error to the end of the log.
CONTEXT = """{txt}
{com}. display "result=$A"
{res}result=1
{txt}
{com}. use prov using "$file" if !addon
{err}variable {bf}addon{sf} not found
{txt}{search r(111), local:r(111);}

end of do-file

{search r(111), local:r(111);}"""


def _failure(stdout: str = "...output...") -> CommandResponse:
    return CommandResponse(
        command='do "main.do"',
        success=False,
        rc=111,
        stdout=stdout,
        stderr=CONTEXT,
        log_path="C:/tmp/run.log",
        error=ErrorEnvelope(
            message="variable addon not found", rc=111, details=CONTEXT,
            command='do "main.do"', log_path="C:/tmp/run.log",
        ),
    )


def test_error_excerpt_is_the_failing_block_in_plain_text():
    assert _error_excerpt(CONTEXT) == (
        '. use prov using "$file" if !addon\nvariable addon not found\nr(111);'
    )


def test_failure_carries_one_copy_of_each_piece():
    envelope = _command_result_envelope("stata_run", "default", _failure())
    assert "stderr" not in envelope.data  # it was error.details again
    assert envelope.error.details.endswith("r(111);")
    assert envelope.error.command is None and envelope.error.log_path is None
    assert envelope.next_actions == []


def test_truncation_favours_the_tail_and_says_how_to_narrow():
    stdout = "HEAD\n" + "x" * 20000 + "\nRESULT TABLE"
    envelope = _command_result_envelope("stata_run", "default", _failure(stdout))
    out = envelope.data["stdout"]
    assert len(out) < 5300
    assert out.startswith("HEAD") and out.endswith("RESULT TABLE")
    assert out.index("[truncated") < 1100  # ~1/5 head, ~4/5 tail
    assert "filter_pattern" in out
    assert envelope.next_actions and "filter_pattern" in envelope.next_actions[0]


def test_prune_envelope_drops_empty_slots_but_not_data():
    payload = {"result": {
        "schema_version": "x", "tool": "stata_run", "success": True, "session_id": None,
        "data": {"stdout": "ok", "stderr": None, "rows": [{"price": None}]},
        "error": None, "artifacts": [], "log": {"path": "a.log", "tail": None},
        "warnings": [], "next_actions": [],
    }}
    assert prune_envelope(payload) == {"result": {
        "schema_version": "x", "tool": "stata_run", "success": True,
        "data": {"stdout": "ok", "rows": [{"price": None}]},
        "log": {"path": "a.log"},
    }}
    assert prune_envelope({"not": "an envelope", "x": None}) == {"not": "an envelope", "x": None}
