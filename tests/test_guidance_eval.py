"""Tests for the guidance evaluation harness and the ``eval-guidance`` command (issue #152).

The tests cover gold-set validation (decision A-48), one-to-one item matching,
per-field exact-match rates including the 0.5 % tolerance boundary, document
level guidance-presence agreement, deterministic bootstrap intervals, the
confusion summary and the replay-only ``run_eval`` command body with the
split-discipline guard.
"""

from __future__ import annotations

import csv
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

import polars as pl
import pytest
from hypothesis import given
from hypothesis import strategies as st
from typer.testing import CliRunner

from edgarpit.cli import app
from edgarpit.guidance import cli_eval, evaluate, llm_extract, regex_extract
from edgarpit.guidance.evaluate import GoldDoc, GoldItem
from edgarpit.schemas import (
    GUIDANCE_BASES,
    GUIDANCE_METRICS,
    GUIDANCE_QUALIFIERS,
    GUIDANCE_UNITS,
)


def make_item(
    *,
    metric: str = "revenue",
    metric_text: str = "revenue",
    basis: str = "gaap",
    period_type: str = "FY",
    fiscal_year: int = 2026,
    fiscal_quarter: int | None = None,
    low: float | None = 100.0,
    high: float | None = 100.0,
    qualifier: str = "point",
    unit: str = "USD",
    currency: str | None = "USD",
    evidence: str = "We expect revenue of $100 million for fiscal 2026.",
) -> GoldItem:
    return GoldItem(
        metric=metric,
        metric_text=metric_text,
        basis=basis,
        period_type=period_type,
        fiscal_year=fiscal_year,
        fiscal_quarter=fiscal_quarter,
        low=low,
        high=high,
        qualifier=qualifier,
        unit=unit,
        currency=currency,
        evidence=evidence,
    )


def make_doc(
    items: list[GoldItem] | tuple[GoldItem, ...] = (),
    *,
    accession: str = "0000000001-26-000001",
    document: str = "doc.htm",
    cik: str = "0000000001",
    ticker: str = "TST",
    split: str = "dev",
    has_guidance: bool | None = None,
    notes: str = "",
) -> GoldDoc:
    if has_guidance is None:
        has_guidance = bool(items)
    return GoldDoc(
        accession=accession,
        document=document,
        cik=cik,
        ticker=ticker,
        split=split,
        has_guidance=has_guidance,
        items=tuple(items),
        notes=notes,
    )


def item_dict(item: GoldItem) -> dict[str, Any]:
    return {
        "metric": item.metric,
        "metric_text": item.metric_text,
        "basis": item.basis,
        "period_type": item.period_type,
        "fiscal_year": item.fiscal_year,
        "fiscal_quarter": item.fiscal_quarter,
        "low": item.low,
        "high": item.high,
        "qualifier": item.qualifier,
        "unit": item.unit,
        "currency": item.currency,
        "evidence": item.evidence,
    }


def doc_dict(doc: GoldDoc, *, include_notes: bool = True) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "accession": doc.accession,
        "document": doc.document,
        "cik": doc.cik,
        "ticker": doc.ticker,
        "split": doc.split,
        "has_guidance": doc.has_guidance,
        "items": [item_dict(item) for item in doc.items],
    }
    if include_notes:
        raw["notes"] = doc.notes
    return raw


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
    return path


def guidance_frame(items: list[GoldItem]) -> pl.DataFrame:
    rows = []
    for item in items:
        row = item_dict(item)
        row.update(
            {
                "cik": "0000000001",
                "accession": "0000000001-26-000001",
                "document": "doc.htm",
                "acceptance_ts": datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
                "ts_imputed": False,
                "source": "regex",
                "extractor_version": "regex-v1",
                "item_no": len(rows) + 1,
            }
        )
        rows.append(row)
    columns = [
        "cik",
        "accession",
        "document",
        "acceptance_ts",
        "ts_imputed",
        "source",
        "extractor_version",
        "item_no",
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
    if not rows:
        return pl.DataFrame(
            schema={
                "cik": pl.String,
                "accession": pl.String,
                "document": pl.String,
                "acceptance_ts": pl.Datetime("us", "UTC"),
                "ts_imputed": pl.Boolean,
                "source": pl.String,
                "extractor_version": pl.String,
                "item_no": pl.Int64,
                "metric": pl.String,
                "metric_text": pl.String,
                "basis": pl.String,
                "period_type": pl.String,
                "fiscal_year": pl.Int64,
                "fiscal_quarter": pl.Int64,
                "low": pl.Float64,
                "high": pl.Float64,
                "qualifier": pl.String,
                "unit": pl.String,
                "currency": pl.String,
                "evidence": pl.String,
            }
        )
    return pl.DataFrame(rows, orient="row").select(columns)


# ---------------------------------------------------------------------------
# load_gold
# ---------------------------------------------------------------------------


def test_load_gold_reads_documents_in_file_order_and_validates_shape(tmp_path: Path) -> None:
    first_doc = make_doc(
        [
            make_item(),
            make_item(
                metric="eps_diluted",
                metric_text="diluted EPS",
                unit="USD/shares",
                low=1.5,
                high=1.7,
                qualifier="range",
                evidence="Diluted EPS is expected to be $1.50 to $1.70.",
            ),
        ],
        notes="two items",
    )
    second_doc = make_doc(
        [], accession="0000000002-26-000001", document="other.htm", cik="0000000002", ticker="TWO"
    )
    path = write_jsonl(
        tmp_path / "gold.jsonl",
        [doc_dict(first_doc), doc_dict(second_doc, include_notes=False)],
    )
    docs = evaluate.load_gold(path)
    assert [doc.accession for doc in docs] == ["0000000001-26-000001", "0000000002-26-000001"]
    assert isinstance(docs[0].items, tuple)
    assert docs[0] == first_doc
    assert docs[1].notes == ""
    assert docs[1].items == ()
    # Numeric ints become floats.
    int_path = write_jsonl(
        tmp_path / "ints.jsonl",
        [
            {
                **doc_dict(make_doc([make_item(low=100, high=100)])),
                "items": [{**item_dict(make_item(low=100, high=100)), "low": 100, "high": 100}],
            }
        ],
    )
    loaded = evaluate.load_gold(int_path)
    assert loaded[0].items[0].low == 100.0
    assert isinstance(loaded[0].items[0].low, float)


def test_load_gold_handles_empty_file(tmp_path: Path) -> None:
    path = tmp_path / "empty.jsonl"
    path.write_text("", encoding="utf-8")
    assert evaluate.load_gold(path) == []


def test_load_gold_raises_os_error_for_missing_file(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        evaluate.load_gold(tmp_path / "missing.jsonl")


@pytest.mark.parametrize(
    ("mutate", "needle"),
    [
        (lambda row: row.update(accession="bad"), "accession"),
        (lambda row: row.update(cik="123"), "cik"),
        (lambda row: row.update(document=""), "document"),
        (lambda row: row.update(ticker=""), "ticker"),
        (lambda row: row.update(split="train"), "split"),
        (lambda row: row.update(has_guidance="yes"), "has_guidance"),
        (lambda row: row.update(notes=5), "notes"),
        (lambda row: row.update(items={}), "items"),
        (lambda row: row.update(extra=1), "unexpected"),
        (lambda row: row.pop("items"), "missing"),
        (lambda row: row.update(has_guidance=False), "has_guidance"),
        (lambda row: row["items"][0].update(metric="not-a-metric"), "metric"),
        (lambda row: row["items"][0].update(basis="adjusted"), "basis"),
        (lambda row: row["items"][0].update(period_type="H"), "period_type"),
        (lambda row: row["items"][0].update(fiscal_year=True), "fiscal_year"),
        (lambda row: row["items"][0].update(fiscal_quarter=1), "fiscal_quarter"),
        (lambda row: row["items"][0].update(qualifier="about"), "qualifier"),
        (lambda row: row["items"][0].update(unit="EUR"), "unit"),
        (lambda row: row["items"][0].update(currency=None), "currency"),
        (lambda row: row["items"][0].update(low=2.0, high=1.0), "low"),
        (lambda row: row["items"][0].update(low=None, high=None), "low"),
        (lambda row: row["items"][0].update(low=float("nan")), "finite"),
        (lambda row: row["items"][0].update(evidence=""), "evidence"),
        (lambda row: row["items"][0].update(evidence="x" * 501), "500"),
        (lambda row: row["items"][0].update(metric_text=""), "metric_text"),
        (lambda row: row["items"][0].pop("basis"), "missing"),
        (lambda row: row["items"][0].update(source="llm"), "unexpected"),
        (lambda row: row["items"][0].update(item_no=1), "unexpected"),
    ],
)
def test_load_gold_rejects_contract_violations(tmp_path: Path, mutate: Any, needle: str) -> None:
    row = doc_dict(make_doc([make_item()]))
    mutate(row)
    path = write_jsonl(tmp_path / "bad.jsonl", [row])
    with pytest.raises(ValueError, match=needle):
        evaluate.load_gold(path)


def test_load_gold_rejects_percent_currency_and_quarter_mismatches(tmp_path: Path) -> None:
    percent = doc_dict(
        make_doc(
            [
                make_item(
                    metric="gross_margin",
                    metric_text="gross margin",
                    unit="percent",
                    currency=None,
                    low=40.0,
                    high=42.0,
                    qualifier="range",
                    evidence="Gross margin is expected to be 40% to 42%.",
                )
            ]
        )
    )
    assert evaluate.load_gold(write_jsonl(tmp_path / "ok.jsonl", [percent]))[0].items[0].unit == (
        "percent"
    )

    bad_currency = doc_dict(
        make_doc(
            [
                make_item(
                    metric="gross_margin",
                    metric_text="gross margin",
                    unit="percent",
                    currency="USD",
                    low=40.0,
                    high=42.0,
                    qualifier="range",
                    evidence="Gross margin is expected to be 40% to 42%.",
                )
            ]
        )
    )
    with pytest.raises(ValueError, match="currency"):
        evaluate.load_gold(write_jsonl(tmp_path / "bad1.jsonl", [bad_currency]))

    bad_quarter = doc_dict(
        make_doc(
            [
                make_item(
                    period_type="Q",
                    fiscal_quarter=None,
                    evidence="Revenue for the quarter is expected to be $100 million.",
                )
            ]
        )
    )
    with pytest.raises(ValueError, match="fiscal_quarter"):
        evaluate.load_gold(write_jsonl(tmp_path / "bad2.jsonl", [bad_quarter]))

    bad_unit_currency = doc_dict(make_doc([make_item(unit="USD/shares", currency="CAD")]))
    with pytest.raises(ValueError, match="unit"):
        evaluate.load_gold(write_jsonl(tmp_path / "bad3.jsonl", [bad_unit_currency]))


def test_load_gold_rejects_malformed_lines_and_duplicates(tmp_path: Path) -> None:
    row = doc_dict(make_doc([make_item()]))
    for name, body, needle in [
        ("malformed", "{not json}\n", "invalid JSON"),
        ("blank", json.dumps(row) + "\n\n", "blank line"),
        ("array", "[]\n", "JSON object"),
    ]:
        path = tmp_path / f"{name}.jsonl"
        path.write_text(body, encoding="utf-8")
        with pytest.raises(ValueError, match=needle):
            evaluate.load_gold(path)
    dup = write_jsonl(tmp_path / "dup.jsonl", [row, row])
    with pytest.raises(ValueError, match="duplicate"):
        evaluate.load_gold(dup)


# ---------------------------------------------------------------------------
# match_items
# ---------------------------------------------------------------------------


def test_match_items_is_one_to_one_on_key_and_greedy_by_evidence_overlap() -> None:
    gold_a = make_item(evidence="Revenue is expected to be one hundred million dollars.")
    gold_b = make_item(evidence="Revenue is expected to be one hundred and twenty million dollars.")
    pred_a = make_item(evidence="Revenue is expected to be one hundred and twenty million dollars.")
    pred_b = make_item(evidence="Revenue is expected to be one hundred million dollars.")
    pairs = evaluate.match_items([pred_a, pred_b], [gold_a, gold_b])
    assert pairs == [(pred_b, gold_a), (pred_a, gold_b)]

    # A different period key never matches.
    other_period = make_item(fiscal_year=2027)
    pairs = evaluate.match_items([other_period], [gold_a])
    assert pairs == [(None, gold_a), (other_period, None)]


def test_match_items_is_deterministic_and_covers_every_item_once() -> None:
    gold = [make_item(evidence="same evidence text"), make_item(evidence="same evidence text")]
    pred = [make_item(evidence="same evidence text")]
    first = evaluate.match_items(pred, gold)
    second = evaluate.match_items(pred, gold)
    assert first == second
    assert len(first) == 2
    assert sum(1 for p, g in first if p is not None and g is not None) == 1
    assert sum(1 for p, g in first if p is None) == 1
    assert sum(1 for p, g in first if g is None) == 0
    assert [g for _, g in first if g is not None] == gold


def test_match_items_evidence_overlap_can_beat_fifo() -> None:
    gold_first = make_item(evidence="alpha beta gamma")
    gold_second = make_item(evidence="alpha beta gamma delta epsilon")
    pred_first = make_item(evidence="alpha beta gamma delta epsilon")
    pred_second = make_item(evidence="alpha beta")
    pairs = evaluate.match_items([pred_first, pred_second], [gold_first, gold_second])
    assert pairs == [(pred_second, gold_first), (pred_first, gold_second)]


# ---------------------------------------------------------------------------
# score
# ---------------------------------------------------------------------------


def test_score_perfect_predictions() -> None:
    item = make_item()
    doc = make_doc([item])
    report = evaluate.score({(doc.accession, doc.document): [item]}, [doc], resamples=50)
    assert report.precision == 1.0
    assert report.recall == 1.0
    assert report.f1 == 1.0
    assert report.matched == 1
    assert report.documents == 1
    assert report.guidance_present_accuracy == 1.0
    assert all(rate == 1.0 for rate in report.field_exact.values())
    assert set(report.field_exact) == set(evaluate._FIELDS)
    assert all(count == 0 for count in report.confusion.values())
    assert report.intervals["f1"] == pytest.approx((1.0, 1.0))


def test_score_all_missed_and_all_spurious() -> None:
    item = make_item()
    doc = make_doc([item])
    missed = evaluate.score({}, [doc], resamples=20)
    assert (missed.precision, missed.recall, missed.f1) == (0.0, 0.0, 0.0)
    assert missed.matched == 0
    assert missed.confusion["missed_item"] == 1
    assert missed.confusion["spurious_item"] == 0
    assert missed.guidance_present_accuracy == 0.0
    assert all(rate == 0.0 for rate in missed.field_exact.values())

    empty_doc = make_doc([], has_guidance=False)
    spurious = evaluate.score(
        {(empty_doc.accession, empty_doc.document): [item]}, [empty_doc], resamples=20
    )
    assert (spurious.precision, spurious.recall, spurious.f1) == (0.0, 0.0, 0.0)
    assert spurious.predicted_items == 1
    assert spurious.gold_items == 0
    assert spurious.confusion["spurious_item"] == 1
    assert spurious.confusion["missed_item"] == 0
    assert spurious.guidance_present_accuracy == 0.0


def test_score_partial_match_counts() -> None:
    matched = make_item(evidence="We expect revenue of $100 million for fiscal 2026.")
    missed = make_item(
        metric="eps_diluted",
        metric_text="EPS",
        unit="USD/shares",
        low=1.0,
        high=1.0,
        evidence="Diluted EPS is expected to be $1.00.",
    )
    spurious = make_item(
        metric="capex",
        metric_text="capital expenditures",
        evidence="Capital expenditures are expected to be $50 million.",
    )
    doc = make_doc([matched, missed])
    report = evaluate.score(
        {(doc.accession, doc.document): [matched, spurious]}, [doc], resamples=10
    )
    assert report.matched == 1
    assert report.predicted_items == 2
    assert report.gold_items == 2
    assert report.precision == pytest.approx(0.5)
    assert report.recall == pytest.approx(0.5)
    assert report.f1 == pytest.approx(0.5)
    assert report.confusion["missed_item"] == 1
    assert report.confusion["spurious_item"] == 1


def test_score_tolerance_boundary_and_null_bounds() -> None:
    gold_item = make_item(low=100.0, high=200.0, qualifier="range")
    doc = make_doc([gold_item])

    at_boundary = make_item(low=99.5, high=201.0, qualifier="range")
    report = evaluate.score({(doc.accession, doc.document): [at_boundary]}, [doc], resamples=10)
    assert report.matched == 1
    assert report.field_exact["low"] == 1.0
    assert report.field_exact["high"] == 1.0

    above_boundary = make_item(low=99.49, high=201.01, qualifier="range")
    report = evaluate.score({(doc.accession, doc.document): [above_boundary]}, [doc], resamples=10)
    assert report.matched == 1
    assert report.field_exact["low"] == 0.0
    assert report.field_exact["high"] == 0.0

    open_gold = make_item(low=None, high=100.0, qualifier="at_most")
    open_doc = make_doc([open_gold])
    open_pred = make_item(low=None, high=100.4, qualifier="at_most")
    report = evaluate.score(
        {(open_doc.accession, open_doc.document): [open_pred]}, [open_doc], resamples=10
    )
    assert report.field_exact["low"] == 1.0
    assert report.field_exact["high"] == 1.0

    wrong_null = make_item(low=50.0, high=100.0, qualifier="at_most")
    report = evaluate.score(
        {(open_doc.accession, open_doc.document): [wrong_null]}, [open_doc], resamples=10
    )
    assert report.field_exact["low"] == 0.0
    assert report.field_exact["high"] == 1.0


def test_score_wrong_scale_and_wrong_basis_errors() -> None:
    gold_item = make_item(low=100.0, high=120.0, qualifier="range", basis="gaap")
    doc = make_doc([gold_item])
    wrong_scale = make_item(
        low=100_000.0,
        high=120_000.0,
        qualifier="range",
        basis="gaap",
        evidence=gold_item.evidence,
    )
    scaled = evaluate.score({(doc.accession, doc.document): [wrong_scale]}, [doc], resamples=10)
    assert scaled.matched == 1
    assert scaled.precision == 1.0
    assert scaled.field_exact["low"] == 0.0
    assert scaled.field_exact["high"] == 0.0
    assert scaled.confusion["wrong_scale"] == 1
    assert scaled.confusion["wrong_basis"] == 0

    wrong_basis = make_item(
        low=100.0, high=120.0, qualifier="range", basis="non_gaap", evidence=gold_item.evidence
    )
    based = evaluate.score({(doc.accession, doc.document): [wrong_basis]}, [doc], resamples=10)
    assert based.matched == 1
    assert based.field_exact["basis"] == 0.0
    assert based.confusion["wrong_basis"] == 1
    assert based.confusion["wrong_scale"] == 0


def test_score_wrong_period_is_reported_from_unmatched_evidence_alignment() -> None:
    gold_item = make_item(fiscal_year=2026)
    wrong_period = make_item(fiscal_year=2027, evidence=gold_item.evidence)
    doc = make_doc([gold_item])
    report = evaluate.score({(doc.accession, doc.document): [wrong_period]}, [doc], resamples=10)
    assert report.matched == 0
    assert report.precision == 0.0
    assert report.recall == 0.0
    assert report.confusion["wrong_period"] == 1
    assert report.confusion["missed_item"] == 0
    assert report.confusion["spurious_item"] == 0


def test_score_guidance_present_accuracy_counts_documents() -> None:
    with_item = make_doc([make_item()], accession="0000000001-26-000001")
    without_item = make_doc([], accession="0000000002-26-000001", has_guidance=False)
    report = evaluate.score(
        {
            (with_item.accession, with_item.document): [make_item()],
            (without_item.accession, without_item.document): [make_item()],
        },
        [with_item, without_item],
        resamples=10,
    )
    assert report.guidance_present_accuracy == pytest.approx(0.5)


def test_score_bootstrap_is_deterministic_and_bounded() -> None:
    docs = []
    preds = {}
    for index in range(6):
        item = make_item(evidence=f"We expect revenue of ${100 + index} million for fiscal 2026.")
        doc = make_doc([item], accession=f"000000000{index}-26-000001")
        docs.append(doc)
        if index % 2 == 0:
            preds[(doc.accession, doc.document)] = [item]
    first = evaluate.score(preds, docs, seed=0, resamples=100)
    second = evaluate.score(preds, docs, seed=0, resamples=100)
    assert first.intervals == second.intervals
    for metric in ("precision", "recall", "f1", "guidance_present_accuracy"):
        interval = first.intervals[metric]
        assert interval is not None
        low, high = interval
        assert 0.0 <= low <= high <= 1.0
    zero = evaluate.score(preds, docs, seed=0, resamples=0)
    assert all(interval is None for interval in zero.intervals.values())
    with pytest.raises(ValueError, match="resamples"):
        evaluate.score(preds, docs, resamples=-1)


def test_score_empty_documents_does_not_divide_by_zero() -> None:
    report = evaluate.score({}, [], resamples=5)
    assert report.documents == 0
    assert (report.precision, report.recall, report.f1) == (0.0, 0.0, 0.0)
    assert report.guidance_present_accuracy == 0.0


def test_report_json_and_markdown_are_deterministic_and_complete() -> None:
    item = make_item()
    doc = make_doc([item])
    report = evaluate.score({(doc.accession, doc.document): [item]}, [doc], seed=3, resamples=25)
    data = json.loads(report.to_json())
    assert data == json.loads(report.to_json())
    assert data["seed"] == 3
    assert data["resamples"] == 25
    assert data["precision"] == 1.0
    assert data["recall"] == 1.0
    assert data["f1"] == 1.0
    assert data["field_exact"]["low"] == 1.0
    assert data["guidance_present_accuracy"] == 1.0
    assert data["intervals"]["f1"] == pytest.approx([1.0, 1.0])
    assert data["confusion"]["missed_item"] == 0
    assert data["sources"]["pred"]["matched"] == 1
    assert data["sources"]["pred"]["field_exact_counts"]["low"] == {"correct": 1, "total": 1}
    markdown = report.to_markdown()
    assert markdown == report.to_markdown()
    for needle in (
        "precision",
        "recall",
        "F1",
        "guidance-presence agreement",
        "field",
        "wrong_scale",
    ):
        assert needle in markdown
    assert "guidance-present accuracy" not in markdown


# ---------------------------------------------------------------------------
# Hypothesis properties
# ---------------------------------------------------------------------------


@st.composite
def gold_item_strategy(draw: st.DrawFn) -> GoldItem:
    metric = draw(st.sampled_from(GUIDANCE_METRICS))
    basis = draw(st.sampled_from(GUIDANCE_BASES))
    period_type = draw(st.sampled_from(["FY", "Q"]))
    fiscal_quarter = None if period_type == "FY" else draw(st.integers(1, 4))
    fiscal_year = draw(st.integers(2020, 2028))
    low = draw(st.one_of(st.none(), st.floats(-1000, 1000, allow_nan=False, allow_infinity=False)))
    high = draw(st.one_of(st.none(), st.floats(-1000, 1000, allow_nan=False, allow_infinity=False)))
    unit = draw(st.sampled_from(GUIDANCE_UNITS))
    currency = None if unit == "percent" else ("USD" if unit.startswith("USD") else "CAD")
    evidence = draw(
        st.sampled_from(
            [
                "revenue is expected to be higher next year",
                "diluted eps is expected to be between one and two dollars",
                "gross margin is expected to be approximately forty percent",
                "capital expenditures are expected to be fifty million dollars",
            ]
        )
    )
    return make_item(
        metric=metric,
        metric_text=draw(st.sampled_from(["revenue", "EPS", "margin", "capex"])),
        basis=basis,
        period_type=period_type,
        fiscal_year=fiscal_year,
        fiscal_quarter=fiscal_quarter,
        low=low,
        high=high,
        qualifier=draw(st.sampled_from(GUIDANCE_QUALIFIERS)),
        unit=unit,
        currency=currency,
        evidence=evidence,
    )


@given(st.lists(gold_item_strategy(), max_size=4), st.lists(gold_item_strategy(), max_size=4))
def test_property_precision_recall_in_range_and_f1_symmetric(
    pred: list[GoldItem], gold: list[GoldItem]
) -> None:
    identifiers = {
        "accession": "0000000001-26-000001",
        "document": "doc.htm",
        "cik": "0000000001",
        "ticker": "TST",
        "split": "dev",
    }
    gold_doc = make_doc(gold, **identifiers)
    report_gold = evaluate.score(
        {(gold_doc.accession, gold_doc.document): pred}, [gold_doc], resamples=10
    )
    assert 0.0 <= report_gold.precision <= 1.0
    assert 0.0 <= report_gold.recall <= 1.0
    assert 0.0 <= report_gold.f1 <= 1.0

    pred_doc = make_doc(pred, **identifiers)
    report_pred = evaluate.score(
        {(pred_doc.accession, pred_doc.document): gold}, [pred_doc], resamples=10
    )
    assert report_gold.f1 == pytest.approx(report_pred.f1)
    assert report_gold.precision == pytest.approx(report_pred.recall)
    assert report_gold.recall == pytest.approx(report_pred.precision)


# ---------------------------------------------------------------------------
# run_eval and the CLI
# ---------------------------------------------------------------------------


def write_fixture_root(
    root: Path,
    *,
    dev_items: list[GoldItem] | None = None,
    test_items: list[GoldItem] | None = None,
    write_metadata: bool = True,
) -> tuple[Path, Path]:
    fixture = root / "guidance"
    docs = fixture / "docs"
    docs.mkdir(parents=True)
    dev_item = make_item()
    test_item = make_item(evidence="Test document guidance sentence.")
    dev_doc = make_doc(
        [dev_item] if dev_items is None else dev_items,
        accession="0000000001-26-000001",
        document="dev.htm",
        split="dev",
    )
    test_doc = make_doc(
        [test_item] if test_items is None else test_items,
        accession="0000000002-26-000001",
        document="test.htm",
        cik="0000000002",
        ticker="TWO",
        split="test",
    )
    gold = write_jsonl(root / "gold.jsonl", [doc_dict(dev_doc), doc_dict(test_doc)])
    (docs / "0000000001-26-000001__dev.htm.txt").write_text("dev text", encoding="utf-8")
    (docs / "0000000002-26-000001__test.htm.txt").write_text("test text", encoding="utf-8")
    if write_metadata:
        with (fixture / "sample.csv").open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                [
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
            )
            writer.writerow(
                [
                    "0000000001-26-000001",
                    "dev.htm",
                    "0000000001",
                    "TST",
                    "US",
                    "2026-01-02T03:04:05Z",
                    "dev",
                    "9",
                    "2026-01-02",
                ]
            )
            writer.writerow(
                [
                    "0000000002-26-000001",
                    "test.htm",
                    "0000000002",
                    "TWO",
                    "CA",
                    "2026-02-03T04:05:06Z",
                    "test",
                    "6",
                    "2026-02-03",
                ]
            )
    return gold, docs


def test_run_eval_regex_writes_reports_and_uses_sample_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gold, docs = write_fixture_root(tmp_path)
    contexts: list[llm_extract.DocContext] = []

    def fake_extract(text: str, ctx: llm_extract.DocContext) -> pl.DataFrame:
        assert text == "dev text"
        contexts.append(ctx)
        return guidance_frame([make_item()])

    monkeypatch.setattr(regex_extract, "extract_regex", fake_extract)
    out = tmp_path / "reports"
    cli_eval.run_eval(gold, docs, source="regex", out=out)
    assert len(contexts) == 1
    ctx = contexts[0]
    assert ctx.cik == "0000000001"
    assert ctx.acceptance_ts == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert ctx.fiscal_year_end_month == 9
    assert ctx.document_date == date(2026, 1, 2)
    assert ctx.ts_imputed is False

    data = json.loads((out / "guidance-eval.json").read_text(encoding="utf-8"))
    assert list(data["sources"]) == ["regex"]
    result = data["sources"]["regex"]
    assert result["precision"] == 1.0
    assert result["recall"] == 1.0
    assert result["f1"] == 1.0
    assert result["documents"] == 1
    assert result["extractor_version"] == "regex-v4"
    assert data["split"] == "dev"
    assert data["final"] is False
    assert data["resamples"] == 1000
    assert "run" not in data
    markdown = (out / "guidance-eval.md").read_text(encoding="utf-8")
    assert "| regex |" in markdown
    assert "precision" in markdown


def test_run_eval_refuses_test_split_without_final(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="final"):
        cli_eval.run_eval(
            tmp_path / "missing.jsonl",
            tmp_path / "missing-docs",
            source="regex",
            split="test",
            final=False,
        )
    result = CliRunner().invoke(
        app,
        [
            "eval-guidance",
            "--gold",
            str(tmp_path / "missing.jsonl"),
            "--docs",
            str(tmp_path / "missing-docs"),
            "--source",
            "regex",
            "--split",
            "test",
        ],
    )
    assert result.exit_code == 2
    assert "final" in result.output


def test_run_eval_final_records_version_time_and_git_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gold, docs = write_fixture_root(tmp_path)
    monkeypatch.setattr(
        regex_extract,
        "extract_regex",
        lambda text, ctx: guidance_frame([make_item(evidence="Test document guidance sentence.")]),
    )
    out = tmp_path / "reports"
    cli_eval.run_eval(gold, docs, source="regex", split="test", final=True, out=out)
    data = json.loads((out / "guidance-eval.json").read_text(encoding="utf-8"))
    assert data["split"] == "test"
    assert data["final"] is True
    run = data["run"]
    assert run["prompt_version"] == llm_extract.PROMPT_VERSION
    assert run["regex_version"] == regex_extract.REGEX_VERSION
    assert run["timestamp"].endswith("Z")
    datetime.fromisoformat(run["timestamp"].replace("Z", "+00:00"))
    assert run["git_sha"] is None or len(run["git_sha"]) == 40
    assert data["sources"]["regex"]["documents"] == 1
    assert data["sources"]["regex"]["precision"] == 1.0


def test_run_eval_llm_replays_recorded_responses_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gold, docs = write_fixture_root(tmp_path)
    recorded = tmp_path / "guidance" / "raw"
    (recorded / "llm").mkdir(parents=True)
    created: list[dict[str, Any]] = []

    class FakeProvider:
        def __init__(self, settings: Any, *, cache: Any, mode: str = "recorded") -> None:
            created.append({"settings": settings, "cache": cache, "mode": mode})

    def fake_extract_llm(
        text: str, ctx: llm_extract.DocContext, provider: Any
    ) -> tuple[pl.DataFrame, llm_extract.ExtractStats]:
        assert isinstance(provider, FakeProvider)
        assert text == "dev text"
        return guidance_frame([make_item()]), llm_extract.ExtractStats(items=1)

    monkeypatch.setattr(cli_eval.llm_provider, "LLMProvider", FakeProvider)
    monkeypatch.setattr(llm_extract, "extract_llm", fake_extract_llm)
    out = tmp_path / "reports"
    cli_eval.run_eval(gold, docs, source="llm", recorded=recorded, out=out)
    assert len(created) == 1
    assert created[0]["mode"] == "recorded"
    assert created[0]["cache"].raw_dir == recorded
    data = json.loads((out / "guidance-eval.json").read_text(encoding="utf-8"))
    result = data["sources"]["llm"]
    assert result["f1"] == 1.0
    assert result["extractor_version"] == llm_extract.PROMPT_VERSION


def test_run_eval_both_sources_lists_llm_then_regex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gold, docs = write_fixture_root(tmp_path)
    recorded = tmp_path / "guidance" / "raw"
    (recorded / "llm").mkdir(parents=True)

    class FakeProvider:
        def __init__(self, settings: Any, *, cache: Any, mode: str = "recorded") -> None:
            assert mode == "recorded"

    monkeypatch.setattr(cli_eval.llm_provider, "LLMProvider", FakeProvider)
    monkeypatch.setattr(
        llm_extract,
        "extract_llm",
        lambda text, ctx, provider: (
            guidance_frame([make_item()]),
            llm_extract.ExtractStats(items=1),
        ),
    )
    monkeypatch.setattr(
        regex_extract,
        "extract_regex",
        lambda text, ctx: guidance_frame([]),
    )
    out = tmp_path / "reports"
    cli_eval.run_eval(gold, docs, source="both", recorded=recorded, out=out)
    data = json.loads((out / "guidance-eval.json").read_text(encoding="utf-8"))
    assert list(data["sources"]) == ["llm", "regex"]
    assert data["sources"]["llm"]["f1"] == 1.0
    assert data["sources"]["regex"]["f1"] == 0.0
    assert "sources" in data
    assert "precision" not in data
    markdown = (out / "guidance-eval.md").read_text(encoding="utf-8")
    assert "| field | llm | regex |" in markdown


def test_run_eval_regex_never_constructs_a_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gold, docs = write_fixture_root(tmp_path)
    monkeypatch.setattr(regex_extract, "extract_regex", lambda text, ctx: guidance_frame([]))

    def fail_provider(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("regex evaluation must not construct an LLM provider")

    monkeypatch.setattr(cli_eval.llm_provider, "LLMProvider", fail_provider)
    cli_eval.run_eval(gold, docs, source="regex", out=tmp_path / "out")


def test_run_eval_validates_inputs_and_missing_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gold, docs = write_fixture_root(tmp_path)
    with pytest.raises(ValueError, match="recorded"):
        cli_eval.run_eval(gold, docs, source="llm", recorded=None)
    with pytest.raises(ValueError, match="source"):
        cli_eval.run_eval(gold, docs, source=cast(Any, "other"))
    with pytest.raises(ValueError, match="split"):
        cli_eval.run_eval(gold, docs, source="regex", split=cast(Any, "train"))
    with pytest.raises(FileNotFoundError, match="recorded"):
        cli_eval.run_eval(gold, docs, source="llm", recorded=tmp_path / "no-such-recorded")
    with pytest.raises(FileNotFoundError, match="docs"):
        cli_eval.run_eval(gold, tmp_path / "no-such-docs", source="regex")

    (docs / "0000000001-26-000001__dev.htm.txt").unlink()
    monkeypatch.setattr(regex_extract, "extract_regex", lambda text, ctx: guidance_frame([]))
    with pytest.raises(FileNotFoundError):
        cli_eval.run_eval(gold, docs, source="regex", out=tmp_path / "out")


def test_run_eval_works_without_sample_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gold, docs = write_fixture_root(tmp_path, write_metadata=False)
    contexts: list[llm_extract.DocContext] = []

    def fake_extract(text: str, ctx: llm_extract.DocContext) -> pl.DataFrame:
        contexts.append(ctx)
        return guidance_frame([])

    monkeypatch.setattr(regex_extract, "extract_regex", fake_extract)
    cli_eval.run_eval(gold, docs, source="regex", out=tmp_path / "out")
    assert contexts[0].fiscal_year_end_month == 12
    assert contexts[0].acceptance_ts == datetime(1970, 1, 1, tzinfo=UTC)


def test_run_eval_rejects_malformed_sample_metadata(tmp_path: Path) -> None:
    gold, docs = write_fixture_root(tmp_path)
    sample = tmp_path / "guidance" / "sample.csv"
    sample.write_text(
        "accession,document,cik,ticker,country,acceptance_ts,split,"
        "fiscal_year_end_month,document_date\n"
        "0000000001-26-000001,dev.htm,0000000001,TST,US,2026-01-02T03:04:05Z,dev,13,2026-01-02\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="fiscal_year_end_month"):
        cli_eval.run_eval(gold, docs, source="regex", out=tmp_path / "out")


def test_cli_eval_guidance_runs_regex_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gold, docs = write_fixture_root(tmp_path)
    monkeypatch.setattr(
        regex_extract, "extract_regex", lambda text, ctx: guidance_frame([make_item()])
    )
    out = tmp_path / "reports"
    result = CliRunner().invoke(
        app,
        [
            "eval-guidance",
            "--gold",
            str(gold),
            "--docs",
            str(docs),
            "--source",
            "regex",
            "--out",
            str(out),
        ],
    )
    assert result.exit_code == 0, result.output
    assert (out / "guidance-eval.json").is_file()
    assert (out / "guidance-eval.md").is_file()
