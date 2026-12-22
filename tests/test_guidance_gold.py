"""Checks for the committed guidance reference labels (decisions A-48, U-3, issue #167).

The committed ``tests/fixtures/guidance/gold.jsonl`` is the disclosed reference
set imported after ``edgarpit label --check`` passed: 160 labelled press
releases in sample order with canonical key order, every evidence substring of
its cleaned document text, only sample documents covered, the dev/test split
kept from ``sample.csv``, and every ``notes`` value rewritten to the U-3
provenance wording without any vendor or model names. ``README.md`` states the
provenance and that scores measure agreement, not accuracy.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from edgarpit.cli import app
from edgarpit.guidance import evaluate, label

FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "guidance"
SAMPLE_PATH = FIXTURE_ROOT / "sample.csv"
GOLD_PATH = FIXTURE_ROOT / "gold.jsonl"
README_PATH = FIXTURE_ROOT / "README.md"
DOCS_DIR = FIXTURE_ROOT / "docs"

REFERENCE_PREFIX = "reference label: LLM annotator, not human-reviewed"
ANNOTATOR_NOTE_PREFIX = f"{REFERENCE_PREFIX}; annotator note: "

DOC_KEYS = [
    "accession",
    "document",
    "cik",
    "ticker",
    "split",
    "has_guidance",
    "items",
    "notes",
]
ITEM_KEYS = [
    "metric",
    "metric_text",
    "basis",
    "period_type",
    "fiscal_year",
    "fiscal_quarter",
    "low",
    "high",
    "qualifier",
    "unit",
    "currency",
    "evidence",
]


def read_sample() -> list[dict[str, str]]:
    with SAMPLE_PATH.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def raw_gold_lines() -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in GOLD_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_committed_gold_validates_with_loader_and_check_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    docs = evaluate.load_gold(GOLD_PATH)
    assert len(docs) == len(raw_gold_lines())
    assert len(docs) >= 150

    monkeypatch.setattr(label, "DEFAULT_DOCS_DIR", DOCS_DIR)
    label.check_gold(GOLD_PATH)
    output = capsys.readouterr().out
    assert "documents: 160 (dev 48, test 112)" in output
    assert "with guidance: 99; without guidance: 61" in output

    result = CliRunner().invoke(app, ["label", "--check", "--gold", str(GOLD_PATH)])
    assert result.exit_code == 0, result.output
    assert "documents: 160" in result.output


def test_committed_gold_covers_only_sample_documents() -> None:
    sample_rows = read_sample()
    sample_keys = [(row["accession"], row["document"]) for row in sample_rows]
    docs = evaluate.load_gold(GOLD_PATH)
    keys = [(doc.accession, doc.document) for doc in docs]
    assert len(keys) == len(set(keys))
    assert len(docs) >= 150
    assert set(keys) <= set(sample_keys)
    assert set(keys) == set(sample_keys)


def test_committed_gold_keeps_sample_order_and_canonical_key_order() -> None:
    sample_rows = read_sample()
    sample_order = [(row["accession"], row["document"]) for row in sample_rows]
    raw = raw_gold_lines()
    keys = [(doc["accession"], doc["document"]) for doc in raw]
    assert keys == [key for key in sample_order if key in set(keys)]
    text = GOLD_PATH.read_text(encoding="utf-8")
    assert text.endswith("\n")
    assert "\n\n" not in text
    assert text.splitlines() == [
        json.dumps(doc, ensure_ascii=False, allow_nan=False) for doc in raw
    ]
    for doc in raw:
        assert list(doc) == DOC_KEYS
        for item in doc["items"]:
            assert list(item) == ITEM_KEYS


def test_committed_gold_keeps_dev_test_split_and_identifiers_from_sample() -> None:
    sample_by_key = {(row["accession"], row["document"]): row for row in read_sample()}
    for doc in evaluate.load_gold(GOLD_PATH):
        sample = sample_by_key[(doc.accession, doc.document)]
        assert doc.split == sample["split"], (doc.accession, doc.document)
        assert doc.cik == sample["cik"], (doc.accession, doc.document)
        assert doc.ticker == sample["ticker"], (doc.accession, doc.document)


def test_every_evidence_is_a_verbatim_substring_of_the_document_text() -> None:
    for doc in evaluate.load_gold(GOLD_PATH):
        text_path = DOCS_DIR / f"{doc.accession}__{doc.document}.txt"
        assert text_path.is_file(), text_path
        text = text_path.read_text(encoding="utf-8")
        for item in doc.items:
            assert 1 <= len(item.evidence) <= 500
            assert item.evidence in text, (doc.accession, doc.document, item.evidence[:80])


def test_notes_use_the_rewritten_reference_provenance() -> None:
    docs = evaluate.load_gold(GOLD_PATH)
    annotated = 0
    plain = 0
    for doc in docs:
        assert doc.notes.startswith(REFERENCE_PREFIX), doc.accession
        if doc.notes == REFERENCE_PREFIX:
            plain += 1
        else:
            assert doc.notes.startswith(ANNOTATOR_NOTE_PREFIX), doc.accession
            remainder = doc.notes[len(ANNOTATOR_NOTE_PREFIX) :]
            assert remainder.strip() == remainder and remainder
            annotated += 1
    assert plain > 0
    assert annotated > 0
    assert plain + annotated == len(docs)


def test_reference_readme_states_provenance_and_agreement() -> None:
    readme = README_PATH.read_text(encoding="utf-8")
    normalized = " ".join(readme.split())
    assert "reference set produced by an LLM annotator" in normalized
    assert "different model from the extractor under evaluation" in normalized
    assert "not reviewed by a person" in normalized
    assert "not human-labelled ground truth" in normalized
    assert "agreement with the reference labels" in normalized
    assert "not accuracy" in normalized
    assert REFERENCE_PREFIX in normalized
    assert "annotator note:" in normalized
