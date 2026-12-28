"""Drift guard for the committed final guidance evaluation report (issue #181).

Re-runs ``edgarpit eval-guidance --source both --split test --final`` from the
committed recordings and checks that ``reports/guidance-eval.json`` and the
Markdown tables still match the committed files. Only the volatile run
metadata (timestamp and git SHA) may differ, because they record when and at
which code commit the final run was made; the extractor versions and every
score must match exactly.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from edgarpit.guidance import cli_eval, llm_extract, regex_extract

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "guidance"
COMMITTED_JSON = ROOT / "reports" / "guidance-eval.json"
COMMITTED_MD = ROOT / "reports" / "guidance-eval.md"
EVALUATION_DOC = ROOT / "docs" / "epic-09-evaluation.md"


def run_committed_evaluation(out: Path) -> None:
    """Run the final test evaluation from the committed recordings into ``out``."""
    cli_eval.run_eval(
        FIXTURE / "gold.jsonl",
        FIXTURE / "docs",
        source="both",
        split="test",
        final=True,
        recorded=FIXTURE / "raw",
        out=out,
    )


def strip_volatile_run_fields(report: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``report`` without the run timestamp and git SHA."""
    result: dict[str, Any] = json.loads(json.dumps(report))
    run = result.get("run")
    assert isinstance(run, dict)
    run.pop("timestamp", None)
    run.pop("git_sha", None)
    return result


def mask_volatile_markdown(text: str) -> str:
    """Mask the run timestamp and git SHA values in the Markdown report."""
    masked = re.sub(r"git_sha=[0-9a-f]+", "git_sha=<sha>", text)
    return re.sub(r"timestamp=[^,\s]+", "timestamp=<timestamp>", masked)


def test_committed_json_is_reproduced_from_the_recorded_responses(tmp_path: Path) -> None:
    run_committed_evaluation(tmp_path)
    fresh = json.loads((tmp_path / "guidance-eval.json").read_text(encoding="utf-8"))
    committed = json.loads(COMMITTED_JSON.read_text(encoding="utf-8"))

    assert strip_volatile_run_fields(fresh) == strip_volatile_run_fields(committed)

    assert committed["split"] == "test"
    assert committed["final"] is True
    assert committed["seed"] == 0
    assert committed["resamples"] == 1000
    run = committed["run"]
    assert run["prompt_version"] == llm_extract.PROMPT_VERSION
    assert run["regex_version"] == regex_extract.REGEX_VERSION
    timestamp = datetime.fromisoformat(run["timestamp"].replace("Z", "+00:00"))
    assert timestamp.tzinfo is not None
    assert run["git_sha"] is None or re.fullmatch(r"[0-9a-f]{40}", run["git_sha"])
    assert list(committed["sources"]) == ["llm", "regex"]
    assert committed["sources"]["llm"]["documents"] == 112
    assert committed["sources"]["regex"]["documents"] == 112
    assert committed["sources"]["llm"]["extractor_version"] == llm_extract.PROMPT_VERSION
    assert committed["sources"]["regex"]["extractor_version"] == regex_extract.REGEX_VERSION


def test_committed_markdown_tables_are_reproduced(tmp_path: Path) -> None:
    run_committed_evaluation(tmp_path)
    fresh = (tmp_path / "guidance-eval.md").read_text(encoding="utf-8")
    committed = COMMITTED_MD.read_text(encoding="utf-8")
    assert mask_volatile_markdown(fresh) == mask_volatile_markdown(committed)


def test_evaluation_doc_discloses_reference_set_provenance() -> None:
    text = EVALUATION_DOC.read_text(encoding="utf-8")
    paragraphs = [part.strip() for part in text.split("\n\n") if part.strip()]
    first_paragraph = paragraphs[1]
    assert "reference set produced by an LLM annotator" in first_paragraph
    assert "not reviewed by a person" in first_paragraph
    assert "agreement with those reference labels" in first_paragraph
    assert "never accuracy" in first_paragraph
    assert "share the same blind spots" in first_paragraph
    assert "FR-3.2" in first_paragraph
    assert "Table — agreement with the reference labels on the test split" in text
    assert "What they do not support" in text
