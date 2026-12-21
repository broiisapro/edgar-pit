"""The body of the ``edgarpit eval-guidance`` command (decision A-49).

The CLI registration in :mod:`edgarpit.cli` parses the final flags and calls
:func:`run_eval`; the body is implemented separately. The command replays
recorded LLM responses from the fixture root and never makes a live provider
call.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal


def run_eval(
    gold: Path,
    docs: Path,
    *,
    source: Literal["llm", "regex", "both"],
    split: Literal["dev", "test"] = "dev",
    final: bool = False,
    recorded: Path | None = None,
    out: Path | None = None,
) -> None:
    """Evaluate extraction sources against the gold set and write the report.

    ``gold`` is the gold JSONL file, ``docs`` the directory of cleaned text
    files, and ``source`` one of ``llm``, ``regex`` or ``both``. ``split``
    selects the ``dev`` (default) or ``test`` documents; evaluating ``test``
    without ``final=True`` is refused with ``ValueError`` (the CLI maps it to
    exit 2), and ``final`` records the run's prompt/pattern version, time and
    git SHA in the output. ``recorded`` is the fixture root holding recorded
    LLM responses (required for the LLM source; read-only replay, never a live
    call); ``out`` is the output directory (default ``reports/``). Writes
    ``guidance-eval.json`` and a Markdown table there. Raises ``ValueError``
    for a refused or malformed invocation, ``OSError``/``LookupError`` for
    missing inputs and ``NotImplementedError`` until implemented.
    """
    raise NotImplementedError("run_eval is not implemented yet")
