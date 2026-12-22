"""Tests for ``query.guidance`` and the ``edgarpit guidance`` command (decision A-50)."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

import doubles
import pit_tables
import pytest
from typer.testing import CliRunner

from edgarpit import query
from edgarpit.cli import app
from edgarpit.query import GuidanceResult, MissingTableError

RUNNER = CliRunner()
AAPL_CIK = "0000320193"
RY_CIK = "0001000275"

T1 = datetime(2025, 10, 30, 20, 5, tzinfo=UTC)
T2 = datetime(2026, 1, 29, 21, 30, 0, tzinfo=UTC)
T3 = datetime(2026, 4, 30, 20, 30, 0, tzinfo=UTC)
T4 = datetime(2026, 7, 30, 20, 30, 0, tzinfo=UTC)

A1 = "0000320193-25-000080"
A2 = "0000320193-26-000010"
A3 = "0000320193-26-000011"
A4 = "0000320193-26-000012"
A5 = "0000320193-26-000020"
RY_ACCESSION = "0001000275-25-000010"

REVENUE_Q_EVIDENCE = (
    "The Company expects first quarter revenue between $105 billion and $110 billion."
)
REVENUE_Q_RAISED = (
    "The Company now expects first quarter revenue between $110 billion and $115 billion."
)
REVENUE_FY_EVIDENCE = "We expect fiscal 2026 revenue between $400 billion and $420 billion."
REVENUE_FY_LOWERED = "We now expect fiscal 2026 revenue between $390 billion and $410 billion."
MARGIN_EVIDENCE = "We anticipate gross margin of approximately 46.5% for the first quarter."
CAPEX_EVIDENCE = "We expect capital expenditures of at least $2 billion for the second quarter."
EPS_EVIDENCE = "We expect fiscal 2026 adjusted earnings per share of C$14.25."


def row(
    *,
    cik: str = AAPL_CIK,
    accession: str,
    document: str = "a8kexhibit991.htm",
    metric: str = "revenue",
    metric_text: str = "revenue",
    basis: str = "gaap",
    period_type: str = "Q",
    fiscal_year: int = 2026,
    fiscal_quarter: int | None = 1,
    low: float | None = 105_000_000_000.0,
    high: float | None = 110_000_000_000.0,
    qualifier: str = "range",
    unit: str = "USD",
    currency: str | None = "USD",
    evidence: str = REVENUE_Q_EVIDENCE,
    source: str = "llm",
    item_no: int = 1,
    acceptance_ts: datetime = T1,
) -> doubles.GuidanceRow:
    return doubles.GuidanceRow(
        cik=cik,
        accession=accession,
        document=document,
        acceptance_ts=acceptance_ts,
        source=source,
        item_no=item_no,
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


def guidance_rows() -> list[doubles.GuidanceRow]:
    return [
        row(accession=A1, low=105_000_000_000.0, high=110_000_000_000.0),
        row(
            accession=A1,
            document="a8kexhibit991.htm",
            metric="gross_margin",
            metric_text="gross margin",
            low=46.5,
            high=46.5,
            qualifier="approximately",
            unit="percent",
            currency=None,
            evidence=MARGIN_EVIDENCE,
            item_no=2,
        ),
        row(
            accession=A2,
            document="a8kexhibit991q1.htm",
            low=110_000_000_000.0,
            high=115_000_000_000.0,
            evidence=REVENUE_Q_RAISED,
            acceptance_ts=T2,
        ),
        row(
            accession=A1,
            period_type="FY",
            fiscal_quarter=None,
            low=400_000_000_000.0,
            high=420_000_000_000.0,
            evidence=REVENUE_FY_EVIDENCE,
            item_no=3,
        ),
        row(
            accession=A3,
            document="a8kexhibit991fy.htm",
            period_type="FY",
            fiscal_quarter=None,
            low=390_000_000_000.0,
            high=410_000_000_000.0,
            evidence=REVENUE_FY_LOWERED,
            acceptance_ts=T3,
        ),
        row(
            accession=A4,
            document="a8kexhibit991q2.htm",
            metric="capex",
            metric_text="capital expenditures",
            period_type="Q",
            fiscal_year=2026,
            fiscal_quarter=2,
            low=2_000_000_000.0,
            high=None,
            qualifier="at_least",
            evidence=CAPEX_EVIDENCE,
            acceptance_ts=T4,
        ),
        row(
            accession=A1,
            document="operating-ex991.htm",
            metric="operating_income",
            metric_text="operating income",
            low=40_000_000_000.0,
            high=42_000_000_000.0,
            evidence="item one",
            item_no=1,
            acceptance_ts=T2,
        ),
        row(
            accession=A1,
            document="operating-ex991.htm",
            metric="operating_income",
            metric_text="operating income",
            low=50_000_000_000.0,
            high=52_000_000_000.0,
            evidence="item two",
            item_no=2,
            acceptance_ts=T2,
        ),
        row(
            accession=A5,
            document="a8kexhibit991.htm",
            metric="free_cash_flow",
            metric_text="free cash flow",
            period_type="FY",
            fiscal_quarter=None,
            low=80_000_000_000.0,
            high=85_000_000_000.0,
            evidence="higher accession",
            acceptance_ts=T3,
        ),
        row(
            accession=A2,
            document="a8kexhibit991.htm",
            metric="free_cash_flow",
            metric_text="free cash flow",
            period_type="FY",
            fiscal_quarter=None,
            low=70_000_000_000.0,
            high=75_000_000_000.0,
            evidence="lower accession",
            acceptance_ts=T3,
        ),
        row(
            accession=A1,
            document="a8kexhibit991.htm",
            source="regex",
            low=104_000_000_000.0,
            high=109_000_000_000.0,
            evidence="regex baseline sentence",
            item_no=1,
        ),
        row(
            cik=RY_CIK,
            accession=RY_ACCESSION,
            document="ry-ex991.htm",
            metric="eps_adjusted",
            metric_text="adjusted earnings per share",
            basis="non_gaap",
            period_type="FY",
            fiscal_quarter=None,
            low=14.25,
            high=14.25,
            qualifier="point",
            unit="CAD/shares",
            currency="CAD",
            evidence=EPS_EVIDENCE,
            source="regex",
            acceptance_ts=datetime(2025, 12, 5, 21, 31, 42, tzinfo=UTC),
        ),
    ]


def build_db(path: Path) -> Path:
    fundamentals = [
        pit_tables.FundamentalRow(
            cik=AAPL_CIK,
            ticker="AAPL",
            field="revenue",
            value=102_500_000_000.0,
            period_end=date(2025, 9, 27),
            accession="0000320193-25-000070",
            acceptance_ts=T1,
        ),
        pit_tables.FundamentalRow(
            cik=RY_CIK,
            ticker="RY",
            field="revenue",
            value=51_464_000_000.0,
            period_end=date(2023, 10, 31),
            accession="0001193125-24-270294",
            acceptance_ts=T1,
            form="40-F",
            unit="CAD",
            currency="CAD",
        ),
    ]
    events = [
        pit_tables.EventRow(
            cik=AAPL_CIK,
            ticker="AAPL",
            accession=A1,
            acceptance_ts=T1,
            item_code="2.02",
        )
    ]
    con = pit_tables.build_pit_db(fundamentals, events, path=path)
    try:
        doubles.create_guidance_tables(con, doubles.guidance_frame(guidance_rows()))
    finally:
        con.close()
    return path


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return build_db(tmp_path / "edgarpit.duckdb")


def by_key(rows: list[GuidanceResult]) -> dict[tuple[str, str, int, int | None], GuidanceResult]:
    return {(row.metric, row.period_type, row.fiscal_year, row.fiscal_quarter): row for row in rows}


def test_guidance_returns_latest_rows_without_lookahead(db_path: Path) -> None:
    before = query.guidance("AAPL", "2025-10-30T20:04:59Z", metric="revenue", db=db_path)
    at_first = query.guidance("AAPL", "2025-10-30T20:05:00Z", metric="revenue", db=db_path)
    after_raise = query.guidance("AAPL", "2026-02-01T00:00:00Z", metric="revenue", db=db_path)
    after_lower = query.guidance("AAPL", "2026-05-01T00:00:00Z", metric="revenue", db=db_path)
    after_capex = query.guidance("AAPL", "2026-08-01T00:00:00Z", db=db_path)

    assert before == []
    first = by_key(at_first)
    assert set(first) == {("revenue", "Q", 2026, 1), ("revenue", "FY", 2026, None)}
    assert (first[("revenue", "Q", 2026, 1)].low, first[("revenue", "Q", 2026, 1)].high) == (
        105_000_000_000.0,
        110_000_000_000.0,
    )
    raised = by_key(after_raise)
    # The raised quarter guidance is visible only from its acceptance time on.
    assert (raised[("revenue", "Q", 2026, 1)].low, raised[("revenue", "Q", 2026, 1)].high) == (
        110_000_000_000.0,
        115_000_000_000.0,
    )
    assert raised[("revenue", "Q", 2026, 1)].accession == A2
    assert raised[("revenue", "FY", 2026, None)].low == 400_000_000_000.0
    lowered = by_key(after_lower)
    # The lowered full-year guidance replaces the earlier one only once accepted.
    lowered_fy = lowered[("revenue", "FY", 2026, None)]
    assert (lowered_fy.low, lowered_fy.high) == (390_000_000_000.0, 410_000_000_000.0)
    assert lowered[("revenue", "FY", 2026, None)].accession == A3
    assert ("capex", "Q", 2026, 2) not in by_key(after_lower)
    assert ("capex", "Q", 2026, 2) in by_key(after_capex)


def test_guidance_filters_by_metric_and_source(db_path: Path) -> None:
    llm = query.guidance("AAPL", "2026-08-01T00:00:00Z", db=db_path)
    regex = query.guidance("AAPL", "2026-08-01T00:00:00Z", source="regex", db=db_path)
    margin = query.guidance("AAPL", "2026-08-01T00:00:00Z", metric="gross_margin", db=db_path)
    unknown = query.guidance("AAPL", "2026-08-01T00:00:00Z", metric="not_a_metric", db=db_path)

    assert {row.source for row in llm} == {"llm"}
    assert {row.source for row in regex} == {"regex"}
    assert len(regex) == 1 and regex[0].low == 104_000_000_000.0
    assert len(margin) == 1
    assert margin[0].metric == "gross_margin"
    assert margin[0].low == pytest.approx(46.5)
    assert margin[0].unit == "percent" and margin[0].currency is None
    assert unknown == []


def test_guidance_ties_break_by_accession_then_item_no(db_path: Path) -> None:
    operating = query.guidance(
        "AAPL", "2026-08-01T00:00:00Z", metric="operating_income", db=db_path
    )
    fcf = query.guidance("AAPL", "2026-08-01T00:00:00Z", metric="free_cash_flow", db=db_path)

    assert len(operating) == 1
    assert operating[0].item_no == 1
    assert operating[0].low == 40_000_000_000.0
    assert operating[0].evidence == "item one"
    assert len(fcf) == 1
    assert fcf[0].accession == A2
    assert fcf[0].low == 70_000_000_000.0
    assert fcf[0].evidence == "lower accession"


def test_guidance_resolves_tickers_and_ciks(db_path: Path) -> None:
    by_ticker = query.guidance("aapl", "2026-02-01T00:00:00Z", metric="gross_margin", db=db_path)
    by_short_cik = query.guidance(
        "320193", "2026-02-01T00:00:00Z", metric="gross_margin", db=db_path
    )
    by_full_cik = query.guidance(
        AAPL_CIK, "2026-02-01T00:00:00Z", metric="gross_margin", db=db_path
    )
    ry = query.guidance("ry", "2026-01-01T00:00:00Z", source="regex", db=db_path)

    assert by_ticker == by_short_cik == by_full_cik
    assert len(ry) == 1
    assert ry[0].ticker == "RY"
    assert ry[0].unit == "CAD/shares" and ry[0].currency == "CAD"
    assert ry[0].metric == "eps_adjusted" and ry[0].basis == "non_gaap"
    with pytest.raises(LookupError, match="ZZZZ"):
        query.guidance("ZZZZ", "2026-02-01T00:00:00Z", db=db_path)


def test_guidance_timestamp_and_argument_validation(db_path: Path) -> None:
    for bad in (datetime(2026, 2, 1, 0, 0), "2026-02-01T00:00:00"):
        with pytest.raises(ValueError, match="timezone"):
            query.guidance("AAPL", bad, db=db_path)
    with pytest.raises(ValueError, match="source"):
        query.guidance("AAPL", "2026-02-01T00:00:00Z", source=cast(Any, "human"), db=db_path)
    offset = query.guidance("AAPL", "2026-02-01T05:00:00+05:00", metric="gross_margin", db=db_path)
    assert len(offset) == 1
    assert offset[0].acceptance_ts.tzinfo is not None
    assert offset[0].acceptance_ts == T1


def test_guidance_works_on_a_phase3_connection_and_leaves_it_open(tmp_path: Path) -> None:
    con = doubles.build_phase3_db(path=tmp_path / "phase3.duckdb")
    try:
        rows = query.guidance("AAPL", "2026-08-01T00:00:00Z", db=con)
        assert [row.metric for row in rows] == ["gross_margin", "revenue"]
        assert con.execute("SELECT 1").fetchone() == (1,)
    finally:
        con.close()


def test_guidance_missing_table_raises_missing_table_error(tmp_path: Path) -> None:
    path = tmp_path / "v1.duckdb"
    con = pit_tables.build_pit_db(path=path)
    con.close()

    with pytest.raises(MissingTableError, match=r"main\.guidance_pit"):
        query.guidance("AAPL", "2026-02-01T00:00:00Z", db=path)


def test_guidance_result_dataclass_fields(db_path: Path) -> None:
    assert tuple(field.name for field in dataclasses.fields(GuidanceResult)) == (
        "cik",
        "ticker",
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
    )
    result = query.guidance("AAPL", "2026-02-01T00:00:00Z", metric="gross_margin", db=db_path)[0]
    assert result.ticker == "AAPL"
    assert result.source == "llm"
    assert result.extractor_version == "prompt-v1"
    assert result.ts_imputed is False
    assert result.acceptance_ts == T1
    assert result.qualifier == "approximately"


def test_cli_guidance_prints_text_and_json(db_path: Path) -> None:
    text_result = RUNNER.invoke(
        app,
        [
            "guidance",
            "--db",
            str(db_path),
            "--ticker",
            "AAPL",
            "--asof",
            "2026-02-01T00:00:00Z",
            "--metric",
            "revenue",
        ],
    )
    assert text_result.exit_code == 0, text_result.output
    assert "metric: revenue" in text_result.stdout
    assert "period: Q 2026 Q1" in text_result.stdout
    assert "low: 110000000000" in text_result.stdout
    assert "high: 115000000000" in text_result.stdout
    assert "unit: USD" in text_result.stdout
    assert "qualifier: range" in text_result.stdout
    assert f"evidence: {REVENUE_Q_RAISED}" in text_result.stdout
    assert f"accession: {A2}" in text_result.stdout
    assert "acceptance_ts: 2026-01-29T21:30:00Z" in text_result.stdout
    # The lowered full-year item also appears, with its own evidence and time.
    assert "period: FY 2026" in text_result.stdout
    assert REVENUE_FY_EVIDENCE in text_result.stdout

    json_result = RUNNER.invoke(
        app,
        [
            "guidance",
            "--db",
            str(db_path),
            "--cik",
            "0000320193",
            "--asof",
            "2026-02-01T00:00:00Z",
            "--metric",
            "gross_margin",
            "--json",
        ],
    )
    assert json_result.exit_code == 0, json_result.output
    payload = json.loads(json_result.stdout)
    assert len(payload) == 1
    assert payload[0]["metric"] == "gross_margin"
    assert payload[0]["unit"] == "percent"
    assert payload[0]["currency"] is None
    assert payload[0]["low"] == 46.5
    assert payload[0]["acceptance_ts"] == "2025-10-30T20:05:00Z"
    assert payload[0]["source"] == "llm"
    assert payload[0]["evidence"] == MARGIN_EVIDENCE


def test_cli_guidance_source_filter_and_error_paths(db_path: Path, tmp_path: Path) -> None:
    regex_result = RUNNER.invoke(
        app,
        [
            "guidance",
            "--db",
            str(db_path),
            "--ticker",
            "AAPL",
            "--asof",
            "2026-08-01T00:00:00Z",
            "--source",
            "regex",
            "--json",
        ],
    )
    assert regex_result.exit_code == 0, regex_result.output
    assert json.loads(regex_result.stdout)[0]["source"] == "regex"

    empty = RUNNER.invoke(
        app,
        [
            "guidance",
            "--db",
            str(db_path),
            "--ticker",
            "AAPL",
            "--asof",
            "2025-01-01T00:00:00Z",
        ],
    )
    assert empty.exit_code == 1
    assert "no llm guidance known" in empty.stderr

    naive = RUNNER.invoke(
        app,
        [
            "guidance",
            "--db",
            str(db_path),
            "--ticker",
            "AAPL",
            "--asof",
            "2026-02-01T00:00:00",
        ],
    )
    assert naive.exit_code == 2
    assert "timezone" in naive.stderr

    unknown = RUNNER.invoke(
        app,
        [
            "guidance",
            "--db",
            str(db_path),
            "--ticker",
            "ZZZZ",
            "--asof",
            "2026-02-01T00:00:00Z",
        ],
    )
    assert unknown.exit_code == 1
    assert "ZZZZ" in unknown.stderr

    v1 = tmp_path / "v1.duckdb"
    pit_tables.build_pit_db(path=v1).close()
    missing = RUNNER.invoke(
        app,
        [
            "guidance",
            "--db",
            str(v1),
            "--ticker",
            "AAPL",
            "--asof",
            "2026-02-01T00:00:00Z",
        ],
    )
    assert missing.exit_code == 1
    assert "main.guidance_pit" in missing.stderr
