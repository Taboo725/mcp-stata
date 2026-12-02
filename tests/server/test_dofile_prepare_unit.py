"""Do-file shaping: quiet includes and run one section after the setup lines."""

from pathlib import Path

import pytest

from mcp_stata import dofile
from mcp_stata.models import CommandResponse, ErrorEnvelope

SOURCE = """\
version 18
include "00_setup.do"
global out "results" ///
    + "/v2"
use "big.dta", clear
**# Data checks
assert _N > 0
**## Sub-check
count
**# Main regressions
regress y x
include "04_macro_build.do"
"""


@pytest.fixture
def dofile_path(tmp_path: Path) -> Path:
    path = tmp_path / "36_main.do"
    path.write_text(SOURCE, encoding="utf-8")
    return path


def _ran(prepared: dofile.PreparedDoFile) -> list[str]:
    return Path(prepared.path).read_text(encoding="utf-8").splitlines()


def test_includes_are_quieted_line_for_line(dofile_path):
    prepared = dofile.prepare(str(dofile_path))
    try:
        ran = _ran(prepared)
        assert len(ran) == len(SOURCE.splitlines())
        assert ran[1] == 'quietly include "00_setup.do"'
        assert ran[-1] == 'quietly include "04_macro_build.do"'
    finally:
        prepared.cleanup()
    assert not Path(prepared.path).exists()


def test_untouched_file_runs_in_place(tmp_path):
    path = tmp_path / "plain.do"
    path.write_text("display 1\n", encoding="utf-8")
    prepared = dofile.prepare(str(path))
    assert prepared.path == str(path) and not prepared.temporary


def test_echo_includes_keeps_the_file(dofile_path):
    prepared = dofile.prepare(str(dofile_path), echo_includes=True)
    assert not prepared.temporary


def test_bookmark_section_runs_after_setup_lines(dofile_path):
    prepared = dofile.prepare(str(dofile_path), section="main reg")
    try:
        assert _ran(prepared) == [
            "version 18",
            'quietly include "00_setup.do"',
            'global out "results" ///',
            '    + "/v2"',
            "**# Main regressions",
            "regress y x",
            'quietly include "04_macro_build.do"',
        ]
        assert prepared.note == "lines 10-12 after 4 setup lines"
    finally:
        prepared.cleanup()


def test_bookmark_section_includes_its_subsections(dofile_path):
    prepared = dofile.prepare(str(dofile_path), section="data checks")
    try:
        assert _ran(prepared)[-4:] == ["**# Data checks", "assert _N > 0", "**## Sub-check", "count"]
    finally:
        prepared.cleanup()


def test_line_range_and_errors(dofile_path):
    prepared = dofile.prepare(str(dofile_path), section="11-11")
    try:
        assert _ran(prepared)[-1] == "regress y x"
        assert "use" not in " ".join(_ran(prepared))  # data loading is not setup
    finally:
        prepared.cleanup()
    with pytest.raises(ValueError, match="outside"):
        dofile.prepare(str(dofile_path), section="5-99")
    with pytest.raises(ValueError, match="Bookmarks in the file: 'Data checks'"):
        dofile.prepare(str(dofile_path), section="robustness")


def test_relative_path_resolves_against_cwd(dofile_path):
    prepared = dofile.prepare(dofile_path.name, cwd=str(dofile_path.parent), section="11")
    try:
        assert prepared.original == str(dofile_path)
    finally:
        prepared.cleanup()


def test_restore_names_the_users_file(dofile_path):
    prepared = dofile.prepare(str(dofile_path), section="main")
    try:
        temp = prepared.path.replace("\\", "/")
        response = CommandResponse(
            command=f'do "{temp}"',
            success=False,
            rc=111,
            stdout=f'. do "{temp}"\nvariable x not found\nr(111);',
            error=ErrorEnvelope(message="variable x not found", rc=111, command=f'do "{temp}"'),
        )
        restored = prepared.restore(response)
    finally:
        prepared.cleanup()
    assert "mcp_stata_" not in restored.stdout
    assert restored.command.endswith("// lines 10-12 after 4 setup lines")
    assert restored.error.command == restored.command
