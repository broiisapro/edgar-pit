"""Tests for the gold-set labelling CLI and guide (decision A-48, issue #159).

The CLI tests drive the Typer command with scripted input through
``CliRunner`` on small temporary samples and cleaned-document texts: add with
accept-or-edit defaults, edit, delete, no guidance, skip and come back, back to
the previous document, quit, resume, a simulated crash between documents and
the atomic write. ``--check`` tests cover valid counts and each kind of broken
gold file; helper tests cover candidate sentences, paging and highlighting,
evidence resolution, the normaliser-backed defaults and sample loading.
"""

from __future__ import annotations

import copy
import csv
import json
import re
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from edgarpit.cli import app
from edgarpit.guidance import label

REPO_ROOT = Path(__file__).resolve().parents[1]
GUIDE_PATH = REPO_ROOT / "docs" / "labelling-guide.md"

RANGE_TEXT = (
    "Acme Corp today announced results for the quarter. For fiscal 2027, we expect "
    "revenue of $1.2 billion to $1.4 billion, representing growth.\n\n"
    "More details follow."
)
MARGIN_TEXT = (
    "For fiscal 2027, we expect gross margin of approximately 42.5%.\n"
    "We also expect capital expenditures of up to C$500 million for fiscal 2027."
)
NO_GUIDANCE_TEXT = "Boring results were reported today.\nNothing forward-looking here.\n"


def sample_row(
    index: int,
    *,
    ticker: str,
    split: str = "dev",
    text: str,
    document_date: date = date(2025, 10, 1),
    fiscal_year_end_month: int = 12,
    country: str = "US",
) -> tuple[dict[str, str], str]:
    """Return one sample CSV row and the cleaned text for document ``index``."""
    accession = f"00000000{index:02d}-15-000001"
    document = f"{ticker.lower()}-ex991.htm"
    row = {
        "accession": accession,
        "document": document,
        "cik": f"00000000{index:02d}",
        "ticker": ticker,
        "country": country,
        "acceptance_ts": f"{document_date.isoformat()}T12:00:00Z",
        "split": split,
        "fiscal_year_end_month": str(fiscal_year_end_month),
        "document_date": document_date.isoformat(),
    }
    return row, text


def write_sample(
    tmp_path: Path, entries: Sequence[tuple[dict[str, str], str]]
) -> tuple[Path, Path, Path]:
    """Create sample.csv and docs/<accession>__<document>.txt for ``entries``."""
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir(exist_ok=True)
    columns = [
        "accession",
        "document",
        "cik",
        "ticker",
        "country",
        "acceptance_ts",
        "split",
        "fiscal_year_end_month",
        "document_date",
    ]
    sample = tmp_path / "sample.csv"
    with sample.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        for row, text in entries:
            writer.writerow({column: row[column] for column in columns})
            (docs_dir / f"{row['accession']}__{row['document']}.txt").write_text(
                text, encoding="utf-8"
            )
    return sample, tmp_path / "gold.jsonl", docs_dir


def read_gold(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def run_label(sample: Path, gold: Path, docs: Path, input_text: str) -> Any:
    """Invoke ``edgarpit label`` with scripted input and return the result."""
    return CliRunner().invoke(
        app,
        [
            "label",
            "--sample",
            str(sample),
            "--gold",
            str(gold),
            "--docs",
            str(docs),
        ],
        input=input_text,
    )


def valid_doc(
    row: dict[str, str], *, has_guidance: bool, items: Sequence[dict[str, Any]] = ()
) -> dict[str, Any]:
    return {
        "accession": row["accession"],
        "document": row["document"],
        "cik": row["cik"],
        "ticker": row["ticker"],
        "split": row["split"],
        "has_guidance": has_guidance,
        "items": list(items),
        "notes": "",
    }


def valid_item(
    evidence: str = (
        "For fiscal 2027, we expect revenue of $1.2 billion to $1.4 billion, representing growth."
    ),
    **overrides: Any,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "metric": "revenue",
        "metric_text": "revenue",
        "basis": "gaap",
        "period_type": "FY",
        "fiscal_year": 2027,
        "fiscal_quarter": None,
        "low": 1_200_000_000.0,
        "high": 1_400_000_000.0,
        "qualifier": "range",
        "unit": "USD",
        "currency": "USD",
        "evidence": evidence,
    }
    item.update(overrides)
    return item


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------


def test_candidates_require_keyword_and_number_and_are_substrings() -> None:
    text = (
        "Reported revenue was $5.0 billion in the quarter.\n\n"
        "We expect fiscal 2027 revenue of $1.2 billion to $1.4 billion. "
        "Outlook improves. Guidance range of 3 to 4 percent for fiscal 2027 remains.\n"
    )
    candidates = label.find_candidates(text)
    assert [candidate.number for candidate in candidates] == [1, 2]
    assert all(candidate.text in text for candidate in candidates)
    assert all(text[candidate.start : candidate.end] == candidate.text for candidate in candidates)
    assert all(len(candidate.text) <= label.MAX_EVIDENCE_CHARS for candidate in candidates)
    assert any("expect" in candidate.text for candidate in candidates)
    assert any("Guidance range" in candidate.text for candidate in candidates)
    assert all("Reported revenue" not in candidate.text for candidate in candidates)
    assert all("Outlook improves" not in candidate.text for candidate in candidates)


def test_long_sentences_are_split_into_bounded_evidence_spans() -> None:
    long_sentence = "We expect revenue of $1.2 billion. " + ("word " * 200) + "done."
    text = long_sentence
    candidates = label.find_candidates(text)
    assert candidates
    assert all(1 <= len(candidate.text) <= label.MAX_EVIDENCE_CHARS for candidate in candidates)
    for candidate in candidates:
        assert text[candidate.start : candidate.end] == candidate.text
        assert candidate.text in text


def test_render_page_header_order_lines_and_highlighting() -> None:
    row = label.SampleRow(
        accession="0000000001-15-000001",
        document="acme-ex991.htm",
        cik="0000000001",
        ticker="ACME",
        split="dev",
        fiscal_year_end_month=12,
        document_date=date(2025, 10, 1),
        country="US",
    )
    candidates = label.find_candidates(RANGE_TEXT)
    assert len(candidates) == 1
    page = label.render_page(
        row,
        RANGE_TEXT,
        candidates,
        index=3,
        total=10,
        split_done={"dev": 2, "test": 1},
        split_total={"dev": 4, "test": 6},
        last_duration=30.0,
        avg_duration=60.0,
        color=False,
    )
    assert "ACME" in page
    assert "2025-10-01" in page
    assert "split dev" in page
    assert "dev 2/4 | test 1/6" in page
    assert "time/doc: last 30s, avg 1m00s" in page
    assert "Candidate sentences (1):" in page
    assert "  1. For fiscal 2027" in page
    assert page.index("Candidate sentences") < page.index("Text:")
    assert "1 | Acme Corp today" in page
    assert "2 | " in page
    assert "\x1b[" not in page

    highlighted = label.render_page(
        row,
        RANGE_TEXT,
        candidates,
        index=1,
        total=1,
        split_done={"dev": 0, "test": 0},
        split_total={"dev": 1, "test": 0},
        last_duration=None,
        avg_duration=None,
        color=True,
    )
    assert "\x1b[1;33m" in highlighted
    assert candidates[0].text in re.sub(r"\x1b\[[0-9;]*m", "", highlighted)


def test_emit_page_uses_the_pager_on_a_terminal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[tuple[str, bool | None]] = []

    def fake_pager(text: str, *, color: bool | None = None) -> None:
        calls.append((text, color))

    monkeypatch.setattr(label.click, "echo_via_pager", fake_pager)
    monkeypatch.setattr(label.sys.stdout, "isatty", lambda: True)
    label._emit_page("page", color=True)
    assert calls == [("page", True)]
    monkeypatch.setattr(label.sys.stdout, "isatty", lambda: False)
    label._emit_page("plain page", color=False)
    assert "plain page" in capsys.readouterr().out


def test_resolve_evidence_forms_and_rejections() -> None:
    lines = [
        "We expect revenue of $1 billion in fiscal 2027.",
        "We expect revenue of $2 billion in fiscal 2027.",
        "We expect revenue of $3 billion in fiscal 2027.",
    ]
    text = "\n".join(lines)
    candidates = label.find_candidates(text)
    assert len(candidates) == 3
    assert label.resolve_evidence("1", text, candidates) == lines[0]
    assert label.resolve_evidence("c2", text, candidates) == lines[1]
    assert label.resolve_evidence("#3", text, candidates) == lines[2]
    assert label.resolve_evidence("", text, candidates) == lines[0]
    assert label.resolve_evidence("", text, candidates, default_evidence=lines[1]) == lines[1]
    assert label.resolve_evidence("2-3", text, candidates) == "\n".join(lines[1:])
    assert label.resolve_evidence("l2", text, candidates) == lines[1]
    assert label.resolve_evidence("line 1-2", text, candidates) == "\n".join(lines[:2])
    assert label.resolve_evidence("c", text, candidates) is None
    assert label.resolve_evidence("cancel", text, candidates) is None
    with pytest.raises(ValueError):
        label.resolve_evidence("99", text, candidates)
    with pytest.raises(ValueError):
        label.resolve_evidence("2-99", text, candidates)
    with pytest.raises(ValueError):
        label.resolve_evidence("nonsense", text, candidates)
    with pytest.raises(ValueError):
        label.resolve_evidence("", text, [], default_evidence="not in text")
    long_text = "x" * 600
    with pytest.raises(ValueError, match="500"):
        label.resolve_evidence("1-1", long_text, [])


def test_infer_item_defaults_uses_normalizer() -> None:
    item = label.infer_item_defaults(
        "For fiscal 2027, we expect revenue of $1.2 billion to $1.4 billion, representing growth.",
        fiscal_year_end_month=12,
        document_date=date(2025, 10, 1),
        country="US",
    )
    assert item.metric == "revenue"
    assert item.metric_text == "revenue"
    assert item.basis == "gaap"
    assert (item.period_type, item.fiscal_year, item.fiscal_quarter) == ("FY", 2027, None)
    assert (item.low, item.high, item.qualifier) == (1_200_000_000.0, 1_400_000_000.0, "range")
    assert (item.unit, item.currency) == ("USD", "USD")
    assert item.evidence.endswith("representing growth.")

    eps = label.infer_item_defaults(
        "Adjusted EPS is expected to be approximately $2.10 for the fourth quarter of fiscal 2026.",
        fiscal_year_end_month=12,
        document_date=date(2025, 10, 1),
        country="US",
    )
    assert eps.metric == "eps_adjusted"
    assert eps.metric_text == "Adjusted EPS"
    assert eps.basis == "non_gaap"
    assert (eps.period_type, eps.fiscal_year, eps.fiscal_quarter) == ("Q", 2026, 4)
    assert (eps.low, eps.high, eps.qualifier) == (2.1, 2.1, "approximately")
    assert (eps.unit, eps.currency) == ("USD/shares", "USD")

    margin = label.infer_item_defaults(
        "Gross margin is expected to be at least 40%.",
        fiscal_year_end_month=12,
        document_date=date(2025, 10, 1),
        country="US",
    )
    assert margin.metric == "gross_margin"
    assert margin.qualifier == "at_least"
    assert margin.low == 40.0 and margin.high is None
    assert margin.unit == "percent" and margin.currency is None

    capex = label.infer_item_defaults(
        "Capital expenditures are expected to be up to C$500 million in fiscal 2027.",
        fiscal_year_end_month=12,
        document_date=date(2025, 10, 1),
        country="CA",
    )
    assert capex.metric == "capex"
    assert capex.metric_text == "Capital expenditures"
    assert capex.qualifier == "at_most"
    assert capex.low is None and capex.high == 500_000_000.0
    assert (capex.unit, capex.currency) == ("CAD", "CAD")

    between = label.infer_item_defaults(
        "We expect revenue between $1.0 billion and $1.2 billion in fiscal 2026.",
        fiscal_year_end_month=12,
        document_date=date(2025, 10, 1),
        country="US",
    )
    assert between.qualifier == "range"
    assert (between.low, between.high) == (1_000_000_000.0, 1_200_000_000.0)
    assert (between.fiscal_year, between.period_type) == (2026, "FY")

    inherited_scale = label.infer_item_defaults(
        "We expect revenue of $1.2 to $1.4 billion in fiscal 2027.",
        fiscal_year_end_month=12,
        document_date=date(2025, 10, 1),
        country="US",
    )
    assert inherited_scale.qualifier == "range"
    assert (inherited_scale.low, inherited_scale.high) == (1_200_000_000.0, 1_400_000_000.0)

    no_number = label.infer_item_defaults(
        "We expect strong growth in the coming year.",
        fiscal_year_end_month=12,
        document_date=date(2025, 10, 1),
        country="US",
    )
    assert no_number.low is None and no_number.high is None
    assert no_number.evidence == "We expect strong growth in the coming year."

    with pytest.raises(ValueError):
        label.infer_item_defaults("", fiscal_year_end_month=12, document_date=date(2025, 1, 1))
    with pytest.raises(ValueError):
        label.infer_item_defaults(
            "x" * 501, fiscal_year_end_month=12, document_date=date(2025, 1, 1)
        )
    with pytest.raises(ValueError):
        label.infer_item_defaults("text", fiscal_year_end_month=13, document_date=date(2025, 1, 1))


def test_validate_doc_and_item_contract() -> None:
    row, text = sample_row(1, ticker="ACME", text=RANGE_TEXT)
    doc = valid_doc(row, has_guidance=True, items=[valid_item()])
    assert label.validate_doc_dict(doc, label="doc", document_text=text) == []
    broken = copy.deepcopy(doc)
    broken["items"][0]["evidence"] = "not in the text"
    assert any(
        "not a substring" in problem
        for problem in label.validate_doc_dict(broken, label="doc", document_text=text)
    )
    no_text = valid_doc(row, has_guidance=False)
    assert label.validate_doc_dict(no_text, label="doc", document_text=text) == []
    margin_doc = valid_doc(
        row,
        has_guidance=True,
        items=[
            valid_item(
                evidence="For fiscal 2027, we expect gross margin of approximately 42.5%.",
                metric="gross_margin",
                metric_text="gross margin",
                period_type="Q",
                fiscal_year=2027,
                fiscal_quarter=1,
                low=42.5,
                high=42.5,
                qualifier="approximately",
                unit="percent",
                currency=None,
            )
        ],
    )
    margin_text = "For fiscal 2027, we expect gross margin of approximately 42.5%."
    assert label.validate_doc_dict(margin_doc, label="doc", document_text=margin_text) == []


def test_labels_directory_is_git_ignored() -> None:
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "labels/" in [line.strip() for line in gitignore.splitlines()]


# --------------------------------------------------------------------------
# CLI flows
# --------------------------------------------------------------------------


def test_cli_add_accept_defaults_and_no_guidance(tmp_path: Path) -> None:
    entries = [
        sample_row(1, ticker="ACME", split="dev", text=RANGE_TEXT),
        sample_row(2, ticker="BETA", split="test", text=NO_GUIDANCE_TEXT),
    ]
    sample, gold, docs = write_sample(tmp_path, entries)
    result = run_label(sample, gold, docs, "a\n\n\nf\nn\n")
    assert result.exit_code == 0, result.output
    assert "ACME" in result.output
    assert "2025-10-01" in result.output
    assert "dev 0/1" in result.output and "test 0/1" in result.output
    assert "Candidate sentences (1):" in result.output
    assert result.output.index("Candidate sentences") < result.output.index("Text:")
    assert re.search(r"^\s*1 \|", result.output, re.MULTILINE)
    assert "Saved ACME" in result.output
    assert "All 2 sample documents are labelled" in result.output

    rows = read_gold(gold)
    assert [row["ticker"] for row in rows] == ["ACME", "BETA"]
    first = rows[0]
    assert first["has_guidance"] is True
    assert first["split"] == "dev"
    assert first["notes"] == ""
    assert list(first) == [
        "accession",
        "document",
        "cik",
        "ticker",
        "split",
        "has_guidance",
        "items",
        "notes",
    ]
    assert len(first["items"]) == 1
    item = first["items"][0]
    assert item["metric"] == "revenue"
    assert item["metric_text"] == "revenue"
    assert item["basis"] == "gaap"
    assert item["period_type"] == "FY"
    assert item["fiscal_year"] == 2027
    assert item["fiscal_quarter"] is None
    assert item["low"] == 1_200_000_000.0
    assert item["high"] == 1_400_000_000.0
    assert item["qualifier"] == "range"
    assert item["unit"] == "USD"
    assert item["currency"] == "USD"
    assert item["evidence"] in RANGE_TEXT
    assert list(item) == list(label.ITEM_FIELDS)
    assert rows[1]["has_guidance"] is False
    assert rows[1]["items"] == []


def test_cli_edit_and_delete_items(tmp_path: Path) -> None:
    entries = [sample_row(1, ticker="ACME", split="dev", text=MARGIN_TEXT)]
    sample, gold, docs = write_sample(tmp_path, entries)
    edits = "\n".join(
        [
            "a",
            "1",  # first candidate: gross margin approximately 42.5%
            "",  # accept inferred defaults
            "a",
            "2",  # second candidate: capex up to C$500 million
            "",  # accept inferred defaults
            "e",
            "1",  # edit item 1
            "",  # keep evidence
            "operating margin",  # metric_text
            "operating_margin",  # metric
            "gaap",  # basis
            "Q",  # period_type
            "2027",  # fiscal_year
            "2",  # fiscal_quarter
            "18",  # low
            "20",  # high
            "range",  # qualifier
            "percent",  # unit
            "d",
            "2",  # delete item 2
            "f",
        ]
    )
    result = run_label(sample, gold, docs, edits + "\n")
    assert result.exit_code == 0, result.output
    rows = read_gold(gold)
    assert len(rows) == 1
    items = rows[0]["items"]
    assert len(items) == 1
    item = items[0]
    assert item["metric"] == "operating_margin"
    assert item["metric_text"] == "operating margin"
    assert item["basis"] == "gaap"
    assert item["period_type"] == "Q"
    assert item["fiscal_year"] == 2027
    assert item["fiscal_quarter"] == 2
    assert (item["low"], item["high"]) == (18.0, 20.0)
    assert item["qualifier"] == "range"
    assert (item["unit"], item["currency"]) == ("percent", None)
    assert item["evidence"] == "For fiscal 2027, we expect gross margin of approximately 42.5%."


def test_cli_forgiving_prompts_reprompt_and_line_range_evidence(tmp_path: Path) -> None:
    text = "Intro line.\nWe expect revenue of $1.2 billion to $1.4 billion in fiscal 2027.\n"
    entries = [sample_row(1, ticker="ACME", split="dev", text=text)]
    sample, gold, docs = write_sample(tmp_path, entries)
    # Add -> bad evidence -> line range -> edit -> bad metric -> valid metric -> save.
    script = "\n".join(
        [
            "bogus",
            "b",
            "a",
            "99",
            "2-2",
            "e",
            "",  # evidence keeps current
            "",  # metric_text keeps
            "bogus_metric",
            "revenue",
            "",  # basis keeps
            "",  # period_type keeps
            "",  # fiscal_year keeps
            "",  # low keeps
            "",  # high keeps
            "",  # qualifier keeps
            "",  # unit keeps
            "f",
        ]
    )
    result = run_label(sample, gold, docs, script + "\n")
    assert result.exit_code == 0, result.output
    assert "unknown action" in result.output
    assert "No previous document" in result.output
    assert "choose one of" in result.output
    rows = read_gold(gold)
    assert len(rows) == 1
    item = rows[0]["items"][0]
    assert item["evidence"] == "We expect revenue of $1.2 billion to $1.4 billion in fiscal 2027."
    assert item["metric"] == "revenue"


def test_cli_no_guidance_asks_before_discarding_items(tmp_path: Path) -> None:
    entries = [sample_row(1, ticker="ACME", split="dev", text=RANGE_TEXT)]
    sample, gold, docs = write_sample(tmp_path, entries)
    script = "a\n\n\nn\nn\nf\n"
    result = run_label(sample, gold, docs, script)
    assert result.exit_code == 0, result.output
    assert "kept items" in result.output
    rows = read_gold(gold)
    assert rows[0]["has_guidance"] is True
    assert len(rows[0]["items"]) == 1


def test_cli_skip_comes_back_later_and_resume(tmp_path: Path) -> None:
    entries = [
        sample_row(1, ticker="ONE", split="dev", text=RANGE_TEXT),
        sample_row(2, ticker="TWO", split="dev", text=NO_GUIDANCE_TEXT),
        sample_row(3, ticker="THREE", split="test", text=NO_GUIDANCE_TEXT),
    ]
    sample, gold, docs = write_sample(tmp_path, entries)
    result = run_label(sample, gold, docs, "s\nn\nn\nn\n")
    assert result.exit_code == 0, result.output
    doc_lines = [line for line in result.output.splitlines() if line.startswith("=== Document")]
    tickers = [line.split(": ")[1].split(" | ")[0] for line in doc_lines]
    assert tickers == ["ONE", "TWO", "THREE", "ONE"]
    rows = read_gold(gold)
    assert [row["ticker"] for row in rows] == ["TWO", "THREE", "ONE"]
    assert all(row["has_guidance"] is False for row in rows)

    before = gold.read_bytes()
    again = run_label(sample, gold, docs, "")
    assert again.exit_code == 0, again.output
    assert "already labelled" in again.output
    assert gold.read_bytes() == before


def test_cli_resume_skips_labelled_documents_and_keeps_their_order(tmp_path: Path) -> None:
    entries = [
        sample_row(1, ticker="ONE", split="dev", text=RANGE_TEXT),
        sample_row(2, ticker="TWO", split="dev", text=NO_GUIDANCE_TEXT),
        sample_row(3, ticker="THREE", split="test", text=NO_GUIDANCE_TEXT),
    ]
    sample, gold, docs = write_sample(tmp_path, entries)
    existing = valid_doc(entries[0][0], has_guidance=True, items=[valid_item()])
    gold.write_text(json.dumps(existing) + "\n", encoding="utf-8")
    result = run_label(sample, gold, docs, "n\nn\n")
    assert result.exit_code == 0, result.output
    assert "TWO" in result.output
    assert "dev 1/2" in result.output
    assert "test 0/1" in result.output
    rows = read_gold(gold)
    assert [row["ticker"] for row in rows] == ["ONE", "TWO", "THREE"]
    assert rows[0] == existing


def test_cli_back_revisits_previous_document_and_updates_it(tmp_path: Path) -> None:
    entries = [
        sample_row(1, ticker="ONE", split="dev", text=RANGE_TEXT),
        sample_row(2, ticker="TWO", split="test", text=NO_GUIDANCE_TEXT),
    ]
    sample, gold, docs = write_sample(tmp_path, entries)
    script = "n\nb\na\n\n\nf\nn\n"
    result = run_label(sample, gold, docs, script)
    assert result.exit_code == 0, result.output
    assert "Back to previous document." in result.output
    rows = read_gold(gold)
    assert [row["ticker"] for row in rows] == ["ONE", "TWO"]
    assert rows[0]["has_guidance"] is True
    assert len(rows[0]["items"]) == 1
    assert rows[1]["has_guidance"] is False


def test_cli_quit_keeps_confirmed_work_and_confirms_dirty_document(tmp_path: Path) -> None:
    entries = [
        sample_row(1, ticker="ONE", split="dev", text=RANGE_TEXT),
        sample_row(2, ticker="TWO", split="dev", text=RANGE_TEXT),
    ]
    sample, gold, docs = write_sample(tmp_path, entries)
    # Confirm ONE, add an item on TWO, try to quit but stay, then finish.
    result = run_label(sample, gold, docs, "n\na\n\n\nq\nn\nf\n")
    assert result.exit_code == 0, result.output
    assert "staying on this document" in result.output
    assert len(read_gold(gold)) == 2

    # Quit with a clean document: confirmed ONE stays, TWO is not written.
    other = tmp_path / "quit"
    other.mkdir()
    sample2, gold2, docs2 = write_sample(other, entries)
    quit_result = run_label(sample2, gold2, docs2, "n\nq\n")
    assert quit_result.exit_code == 0, quit_result.output
    assert "Quit; confirmed documents are saved" in quit_result.output
    assert [row["ticker"] for row in read_gold(gold2)] == ["ONE"]
    resumed = run_label(sample2, gold2, docs2, "n\n")
    assert resumed.exit_code == 0, resumed.output
    assert [row["ticker"] for row in read_gold(gold2)] == ["ONE", "TWO"]


def test_simulated_crash_between_documents_keeps_confirmed_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entries = [
        sample_row(1, ticker="ONE", split="dev", text=RANGE_TEXT),
        sample_row(2, ticker="TWO", split="test", text=NO_GUIDANCE_TEXT),
    ]
    sample, gold, docs = write_sample(tmp_path, entries)
    scripted = iter(["n", "boom"])
    calls = 0

    def crashing_input(prompt: str = "") -> str:
        nonlocal calls
        calls += 1
        try:
            value = next(scripted)
        except StopIteration:
            raise EOFError from None
        if value == "boom":
            raise RuntimeError("simulated crash")
        return value

    monkeypatch.setattr("builtins.input", crashing_input)
    with pytest.raises(RuntimeError, match="simulated crash"):
        label.run_labeller(sample, gold, docs_dir=docs)
    rows = read_gold(gold)
    assert [row["ticker"] for row in rows] == ["ONE"]
    assert rows[0]["has_guidance"] is False
    # No temporary file was left behind.
    assert not list(tmp_path.glob(".gold.jsonl.*.tmp"))

    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    label.run_labeller(sample, gold, docs_dir=docs)
    rows = read_gold(gold)
    assert [row["ticker"] for row in rows] == ["ONE", "TWO"]


def test_atomic_write_gold_leaves_old_file_untouched_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row, _ = sample_row(1, ticker="ONE", split="dev", text=RANGE_TEXT)
    path = tmp_path / "gold.jsonl"
    original = valid_doc(row, has_guidance=False)
    path.write_text(json.dumps(original) + "\n", encoding="utf-8")
    before = path.read_bytes()

    replacement = valid_doc(row, has_guidance=True, items=[valid_item()])

    def failing_replace(source: Any, destination: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(label.os, "replace", failing_replace)
    with pytest.raises(OSError, match="disk full"):
        label.atomic_write_gold(path, [label.LabelDoc.from_dict(replacement)])
    assert path.read_bytes() == before
    assert not list(tmp_path.glob(".gold.jsonl.*.tmp"))

    monkeypatch.undo()
    label.atomic_write_gold(path, [label.LabelDoc.from_dict(replacement)])
    assert read_gold(path) == [replacement]


def test_load_sample_rejects_malformed_files(tmp_path: Path) -> None:
    sample, _, _ = write_sample(tmp_path, [sample_row(1, ticker="ONE", text="x")])
    assert len(label.load_sample(sample)) == 1
    bad = tmp_path / "bad.csv"
    bad.write_text("accession,document\n1,2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="missing columns"):
        label.load_sample(bad)
    row, _ = sample_row(2, ticker="TWO", text="x")
    row["split"] = "other"
    bad2 = tmp_path / "bad2.csv"
    bad2.write_text(
        ",".join(row) + "\n" + ",".join(row[key] for key in row) + "\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="bad split"):
        label.load_sample(bad2)


# --------------------------------------------------------------------------
# --check
# --------------------------------------------------------------------------


def _check(tmp_path: Path, docs_text: dict[str, str], gold_lines: Sequence[str]) -> Any:
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir(exist_ok=True)
    for name, text in docs_text.items():
        (docs_dir / name).write_text(text, encoding="utf-8")
    gold = tmp_path / "gold.jsonl"
    gold.write_text("\n".join(gold_lines) + ("\n" if gold_lines else ""), encoding="utf-8")
    return gold


def test_check_gold_valid_prints_counts_and_does_not_modify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row_one, _ = sample_row(1, ticker="ONE", split="dev", text=RANGE_TEXT)
    row_two, _ = sample_row(2, ticker="TWO", split="test", text=NO_GUIDANCE_TEXT)
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    (docs_dir / f"{row_one['accession']}__{row_one['document']}.txt").write_text(
        RANGE_TEXT, encoding="utf-8"
    )
    (docs_dir / f"{row_two['accession']}__{row_two['document']}.txt").write_text(
        NO_GUIDANCE_TEXT, encoding="utf-8"
    )
    gold = tmp_path / "gold.jsonl"
    gold.write_text(
        json.dumps(valid_doc(row_one, has_guidance=True, items=[valid_item()]))
        + "\n"
        + json.dumps(valid_doc(row_two, has_guidance=False))
        + "\n",
        encoding="utf-8",
    )
    before = gold.read_bytes()
    monkeypatch.setattr(label, "DEFAULT_DOCS_DIR", docs_dir)
    result = CliRunner().invoke(app, ["label", "--check", "--gold", str(gold)])
    assert result.exit_code == 0, result.output
    assert "documents: 2 (dev 1, test 1)" in result.output
    assert "with guidance: 1; without guidance: 1" in result.output
    assert "items: 1 (range 1, point 0)" in result.output
    assert "metrics: revenue=1" in result.output
    assert gold.read_bytes() == before


def test_check_gold_reports_each_contract_violation_and_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row, _ = sample_row(1, ticker="ONE", split="dev", text=RANGE_TEXT)
    text_name = f"{row['accession']}__{row['document']}.txt"
    good_doc = valid_doc(row, has_guidance=True, items=[valid_item()])
    monkeypatch.setattr(label, "DEFAULT_DOCS_DIR", tmp_path / "docs")

    cases: list[tuple[str, list[str], str]] = []

    cases.append(("invalid json", ["{"], "invalid JSON"))

    broken = copy.deepcopy(good_doc)
    broken["items"][0]["evidence"] = "evidence not present in the document"
    cases.append(("evidence substring", [json.dumps(broken)], "not a substring"))

    broken = copy.deepcopy(good_doc)
    broken["split"] = "other"
    cases.append(("bad split", [json.dumps(broken)], "split must be dev or test"))

    broken = copy.deepcopy(good_doc)
    broken["items"][0]["period_type"] = "FY"
    broken["items"][0]["fiscal_quarter"] = 1
    cases.append(("FY quarter", [json.dumps(broken)], "fiscal_quarter must be null"))

    broken = copy.deepcopy(good_doc)
    broken["items"][0]["period_type"] = "Q"
    broken["items"][0]["fiscal_quarter"] = None
    cases.append(("Q no quarter", [json.dumps(broken)], "fiscal_quarter is required"))

    broken = copy.deepcopy(good_doc)
    broken["items"][0]["unit"] = "percent"
    cases.append(("percent currency", [json.dumps(broken)], "currency must be null"))

    broken = copy.deepcopy(good_doc)
    broken["items"][0]["currency"] = None
    cases.append(("missing currency", [json.dumps(broken)], "currency is required"))

    broken = copy.deepcopy(good_doc)
    broken["items"][0]["currency"] = "CAD"
    cases.append(("currency mismatch", [json.dumps(broken)], "does not match unit"))

    broken = copy.deepcopy(good_doc)
    broken["items"][0]["low"] = 2_000_000_000.0
    cases.append(("low above high", [json.dumps(broken)], "low must not exceed high"))

    broken = copy.deepcopy(good_doc)
    broken["items"][0]["low"] = None
    broken["items"][0]["high"] = None
    cases.append(("no bounds", [json.dumps(broken)], "at least one of low/high"))

    broken = copy.deepcopy(good_doc)
    broken["items"] = []
    cases.append(("true no items", [json.dumps(broken)], "at least one item"))

    broken = copy.deepcopy(good_doc)
    broken["has_guidance"] = False
    cases.append(("false with items", [json.dumps(broken)], "empty items list"))

    broken = copy.deepcopy(good_doc)
    broken["items"][0]["metric"] = "not_a_metric"
    cases.append(("bad metric", [json.dumps(broken)], "metric must be one of"))

    broken = copy.deepcopy(good_doc)
    broken["items"][0]["qualifier"] = "maybe"
    cases.append(("bad qualifier", [json.dumps(broken)], "qualifier must be one of"))

    broken = copy.deepcopy(good_doc)
    broken["items"][0]["basis"] = "cash"
    cases.append(("bad basis", [json.dumps(broken)], "basis must be one of"))

    broken = copy.deepcopy(good_doc)
    broken["items"][0]["unit"] = "EUR"
    cases.append(("bad unit", [json.dumps(broken)], "unit must be one of"))

    broken = copy.deepcopy(good_doc)
    broken["items"][0]["evidence"] = "x" * 501
    cases.append(("long evidence", [json.dumps(broken)], "evidence length"))

    broken = copy.deepcopy(good_doc)
    broken["extra"] = 1
    cases.append(("extra field", [json.dumps(broken)], "unexpected fields"))

    broken = copy.deepcopy(good_doc)
    del broken["ticker"]
    cases.append(("missing field", [json.dumps(broken)], "missing fields"))

    broken = copy.deepcopy(good_doc)
    broken["items"][0]["low"] = True
    cases.append(("bool bound", [json.dumps(broken)], "low must be a finite number"))

    broken = copy.deepcopy(good_doc)
    broken["items"][0]["evidence"] = "x"
    cases.append(("missing text file", [json.dumps(broken)], "text file not found"))

    for name, lines, expected in cases:
        case_dir = tmp_path / name.replace(" ", "_")
        case_dir.mkdir()
        docs_dir = case_dir / "docs"
        docs_dir.mkdir()
        if name != "missing text file":
            (docs_dir / text_name).write_text(RANGE_TEXT, encoding="utf-8")
        gold = case_dir / "gold.jsonl"
        gold.write_text("\n".join(lines) + "\n", encoding="utf-8")
        monkeypatch.setattr(label, "DEFAULT_DOCS_DIR", docs_dir)
        result = CliRunner().invoke(app, ["label", "--check", "--gold", str(gold)])
        assert result.exit_code == 1, (name, result.output)
        assert "Problems:" in result.output, name
        assert expected in result.output, (name, result.output)
        assert gold.read_text(encoding="utf-8") == "\n".join(lines) + "\n"

    # Duplicate documents and blank lines: duplicate reported, blank line ignored.
    duplicate_dir = tmp_path / "duplicate"
    duplicate_dir.mkdir()
    docs_dir = duplicate_dir / "docs"
    docs_dir.mkdir()
    (docs_dir / text_name).write_text(RANGE_TEXT, encoding="utf-8")
    gold = duplicate_dir / "gold.jsonl"
    line = json.dumps(good_doc)
    gold.write_text(f"{line}\n\n{line}\n", encoding="utf-8")
    monkeypatch.setattr(label, "DEFAULT_DOCS_DIR", docs_dir)
    duplicate_result = CliRunner().invoke(app, ["label", "--check", "--gold", str(gold)])
    assert duplicate_result.exit_code == 1
    assert "duplicate document" in duplicate_result.output


def test_check_gold_missing_file_exits_1(tmp_path: Path) -> None:
    missing = tmp_path / "missing.jsonl"
    result = CliRunner().invoke(app, ["label", "--check", "--gold", str(missing)])
    assert result.exit_code == 1
    assert "No such file" in result.output or "FileNotFoundError" in result.output


def test_labelling_guide_documents_the_rules_and_ten_examples() -> None:
    guide = GUIDE_PATH.read_text(encoding="utf-8")
    for phrase in (
        "forward-looking",
        "company-issued",
        "numeric",
        "reported results",
        "third-party",
        "long-term aspirations",
        "ranges for unrelated",
        "approximately",
        "per-share",
        "margins",
        "Reaffirmed",
        "Multiple periods",
    ):
        assert phrase.lower() in guide.lower(), phrase
    for number in range(1, 11):
        assert re.search(rf"^{number}\. \*\*", guide, re.MULTILINE) is not None, number
    assert "edgarpit label --check" in guide
