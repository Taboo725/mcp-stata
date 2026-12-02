"""Shape a do-file before it runs: quiet its includes, or run just one part.

Two things made long do-files expensive to work with through the server:

* ``include "00_setup.do"`` echoes every line of the setup file into the
  output, on every run. That echo is noise: it pushed real results out of the
  returned window. ``quietly include`` runs the same code, keeps its locals and
  still prints its errors, so includes are rewritten that way -- line for line,
  so line numbers do not move.
* An error near the end of a long file surfaced only after minutes of work
  before it. ``section`` runs one part -- a line range or a ``**#`` bookmark --
  after the file's setup statements, so a fix can be checked in seconds.

When nothing needs changing the original file runs untouched.
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

_INCLUDE_RE = re.compile(r"^(\s*)(include\s)", re.IGNORECASE)
_BOOKMARK_RE = re.compile(r"^\s*\*\*(#+)\s*(.*?)\s*$")
_RANGE_RE = re.compile(r"^\s*(\d+)\s*(?:[-:]\s*(\d+))?\s*$")
# Statements that set up state the rest of the file relies on, and are cheap
# to repeat: settings, paths, macros and includes. Data-loading is not among
# them -- a section that needs data should load it, or run on a session that
# already holds it.
_SETUP_RE = re.compile(
    r"^\s*(?:(?:qui|quietly|cap|capture)\s+)*"
    r"(?:include|global|gl|local|loc|cd|adopath|sysdir|version|set|macro)\b",
    re.IGNORECASE,
)


@dataclass
class PreparedDoFile:
    path: str
    original: str
    # What ran, when it is not simply the whole file: "lines 120-180 after 4 setup lines".
    note: Optional[str] = None

    @property
    def temporary(self) -> bool:
        return self.path != self.original

    def restore(self, response: Any) -> Any:
        """Name the user's file, not the temporary copy, in a CommandResponse."""
        if not self.temporary:
            return response

        def fix(text: Optional[str]) -> Optional[str]:
            if not text:
                return text
            for form in {self.path, self.path.replace("\\", "/")}:
                text = text.replace(form, self.original)
            return text

        command = fix(response.command)
        if self.note:
            command = f"{command}  // {self.note}"
        error = response.error
        if error is not None:
            error = error.model_copy(update={
                "message": fix(error.message), "details": fix(error.details), "command": command,
            })
        return response.model_copy(update={
            "command": command, "stdout": fix(response.stdout), "stderr": fix(response.stderr), "error": error,
        })

    def cleanup(self) -> None:
        if self.temporary:
            try:
                os.unlink(self.path)
            except OSError:
                pass


def prepare(path: str, *, cwd: Optional[str] = None, section: Optional[str] = None,
            echo_includes: bool = False) -> PreparedDoFile:
    """Return the file to run in place of *path*.

    Raises ``ValueError`` when *section* cannot be resolved; any other problem
    reading the file leaves it to Stata to report.
    """
    source = Path(path)
    if not source.is_absolute() and cwd:
        source = Path(cwd) / source
    try:
        original = source.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        if section:
            raise ValueError(f"Cannot read {source} to select section {section!r}.")
        return PreparedDoFile(path, path)

    lines, note = original, None
    if section:
        start, end = _locate(original, section)
        preamble = _preamble(original, start)
        lines = preamble + original[start:end]
        note = f"lines {start + 1}-{end}" + (f" after {len(preamble)} setup lines" if preamble else "")
    if not echo_includes:
        lines = [_INCLUDE_RE.sub(r"\1quietly \2", line) for line in lines]

    if lines == original:
        return PreparedDoFile(path, path)
    fd, temp_path = tempfile.mkstemp(prefix="mcp_stata_", suffix=f"_{source.stem}.do")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    return PreparedDoFile(temp_path, str(source), note)


def _locate(lines: list[str], section: str) -> tuple[int, int]:
    """``[start, end)`` of *section*: ``"120-180"``, ``"120"``, or bookmark text."""
    match = _RANGE_RE.match(section)
    if match:
        first = int(match.group(1))
        last = int(match.group(2) or first)
        if not 1 <= first <= last <= len(lines):
            raise ValueError(f"Line range {section!r} is outside the file's 1-{len(lines)} lines.")
        return first - 1, last

    wanted = section.strip().lower()
    marks = [(i, len(m.group(1)), m.group(2)) for i, line in enumerate(lines)
             if (m := _BOOKMARK_RE.match(line))]
    for pos, (start, level, title) in enumerate(marks):
        if wanted in title.lower():
            end = next((i for i, lvl, _ in marks[pos + 1:] if lvl <= level), len(lines))
            return start, end
    titles = ", ".join(repr(t) for _, _, t in marks) or "none"
    raise ValueError(f"No **# bookmark matches {section!r}. Bookmarks in the file: {titles}.")


def _preamble(lines: list[str], start: int) -> list[str]:
    """Setup statements before the first bookmark (or *start*), with their ``///`` continuations."""
    stop = next((i for i, line in enumerate(lines) if _BOOKMARK_RE.match(line)), start)
    kept: list[str] = []
    continuing = False
    for line in lines[: min(stop, start)]:
        if continuing or _SETUP_RE.match(line):
            kept.append(line)
            continuing = line.rstrip().endswith("///")
    return kept
