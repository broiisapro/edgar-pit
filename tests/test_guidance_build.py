"""Tests for deriving ``raw.guidance`` at build time and the dbt guidance model."""

from __future__ import annotations

import csv
import json
import shutil
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

import doubles
import duckdb
import polars as pl
import pytest
from dbt.cli.main import dbtRunner, dbtRunnerResult

from edgarpit.devdb import create_dev_db
from edgarpit.guidance.llm_extract import PROMPT_VERSION, build_messages
from edgarpit.guidance.regex_extract import REGEX_VERSION
from edgarpit.llm.provider import request_key
from edgarpit.load import BUILD_INFO_NAME, _ingest_guidance, build_from_raw
from edgarpit.rawcache import RawCache
from edgarpit.schemas import GUIDANCE_COLUMNS, GuidanceSchema
from edgarpit.text.clean import html_to_text

REPO_ROOT = Path(__file__).resolve().parents[1]
TRANSFORM_DIR = REPO_ROOT / "transform"
STAGING_DIR = Path(__file__).parent / "fixtures" / "staging"
FIXTURE_RAW = Path(__file__).parent / "fixtures" / "sec"

APPLE_CIK = "0000320193"
SHOP_CIK = "0001594805"
APPLE_ACCEPTANCE = datetime(2025, 7, 31, 20, 30, 25, tzinfo=UTC)
SHOP_ACCEPTANCE = datetime(2026, 1, 1, 3, 0, 0, tzinfo=UTC)
REVENUE_EVIDENCE = (
    "The Company expects fourth quarter revenue between $100 billion and $105 billion."
)
CAPEX_EVIDENCE = (
    "The company projects capital expenditures of approximately $1.2 billion for fiscal 2026."
)
SHOP_EVIDENCE = "The Company expects next quarter revenue of $10 billion."


def fiscal_filings(rows: list[tuple[str, str, date, date]]) -> pl.DataFrame:
    return pl.DataFrame(
        rows,
        schema={
            "cik": pl.String,
            "form": pl.String,
            "report_date": pl.Date,
            "filing_date": pl.Date,
        },
        orient="row",
    )


def apple_filings() -> pl.DataFrame:
    return fiscal_filings([(APPLE_CIK, "10-K", date(2024, 9, 28), date(2024, 11, 1))])


def stored_response(content: str) -> bytes:
    return json.dumps(
        {
            "content": content,
            "finish_reason": "stop",
            "prompt_tokens": 100,
            "completion_tokens": 50,
        }
    ).encode("utf-8")


def write_response(
    cache: RawCache,
    *,
    cik: str,
    accession: str,
    text: str,
    content: str,
    extractor_version: str = PROMPT_VERSION,
) -> str:
    key = request_key(
        build_messages(text),
        accession=accession,
        extractor_version=extractor_version,
    )
    cache.write(
        "llm",
        cik,
        key,
        stored_response(content),
        url="https://llm.example/v1/chat/completions",
        http_status=200,
    )
    return key


def llm_payload(evidence: str, *, period: str) -> str:
    return json.dumps(
        {
            "items": [
                {
                    "metric": "revenue",
                    "metric_text": "revenue",
                    "basis": "gaap",
                    "period": period,
                    "low": "$100 billion",
                    "high": "$105 billion",
                    "qualifier": "range",
                    "unit": "USD",
                    "evidence": evidence,
                }
            ]
        }
    )


# --- _ingest_guidance: regex and llm sources --------------------------------


def test_ingest_guidance_runs_regex_over_every_ex991_in_filings_text(tmp_path: Path) -> None:
    cache = RawCache(tmp_path / "cache")
    rows = [
        doubles.FilingsTextRow(
            accession="0000320193-25-000071",
            document="aapl-20250731.htm",
            section="2.02",
            text="Item 2.02\n\nThe Company expects fourth quarter revenue between "
            "$700 billion and $800 billion.",
            acceptance_ts=APPLE_ACCEPTANCE,
            cik=APPLE_CIK,
            doc_type="primary",
        ),
        doubles.FilingsTextRow(
            accession="0000320193-25-000071",
            document="aapl-20250731ex991.htm",
            section="unsegmented",
            text=f"Apple reports third quarter results.\n{REVENUE_EVIDENCE}",
            acceptance_ts=APPLE_ACCEPTANCE,
            cik=APPLE_CIK,
            doc_type="EX-99.1",
        ),
        doubles.FilingsTextRow(
            accession="0000320193-25-000099",
            document="non202ex991.htm",
            section="unsegmented",
            text=f"Apple reports results.\n{CAPEX_EVIDENCE}",
            acceptance_ts=datetime(2025, 12, 1, 12, 0, 0, tzinfo=UTC),
            cik=APPLE_CIK,
            doc_type="EX-99.1",
            ts_imputed=True,
        ),
    ]
    text = doubles.filings_text_frame(rows)

    guidance = _ingest_guidance(cache, text, apple_filings())

    GuidanceSchema.validate(guidance)
    assert guidance.columns == GUIDANCE_COLUMNS
    assert guidance.height == 2
    rows_out = guidance.to_dicts()
    assert all(row["source"] == "regex" for row in rows_out)
    assert all(row["extractor_version"] == REGEX_VERSION for row in rows_out)
    assert [row["metric"] for row in rows_out] == ["revenue", "capex"]
    by_document = {row["document"]: row for row in rows_out}
    assert set(by_document) == {"aapl-20250731ex991.htm", "non202ex991.htm"}
    assert by_document["aapl-20250731ex991.htm"]["acceptance_ts"] == APPLE_ACCEPTANCE
    assert by_document["aapl-20250731ex991.htm"]["ts_imputed"] is False
    assert by_document["aapl-20250731ex991.htm"]["low"] == 100_000_000_000.0
    assert by_document["aapl-20250731ex991.htm"]["high"] == 105_000_000_000.0
    assert by_document["aapl-20250731ex991.htm"]["evidence"] == REVENUE_EVIDENCE
    assert by_document["non202ex991.htm"]["ts_imputed"] is True
    assert by_document["non202ex991.htm"]["metric"] == "capex"
    assert by_document["non202ex991.htm"]["evidence"] == CAPEX_EVIDENCE


def test_ingest_guidance_replays_only_current_prompt_responses_for_the_text(
    tmp_path: Path,
) -> None:
    cache = RawCache(tmp_path / "cache")
    document_text = f"Apple reports third quarter results.\n{REVENUE_EVIDENCE}"
    text = doubles.filings_text_frame(
        [
            doubles.FilingsTextRow(
                accession="0000320193-25-000071",
                document="aapl-20250731ex991.htm",
                section="unsegmented",
                text=document_text,
                acceptance_ts=APPLE_ACCEPTANCE,
                cik=APPLE_CIK,
                doc_type="EX-99.1",
            )
        ]
    )
    write_response(
        cache,
        cik=APPLE_CIK,
        accession="0000320193-25-000071",
        text=document_text,
        content=llm_payload(REVENUE_EVIDENCE, period="the fourth quarter"),
    )
    # A response recorded for an older prompt version is ignored.
    write_response(
        cache,
        cik=APPLE_CIK,
        accession="0000320193-25-000071",
        text=document_text,
        content=json.dumps(
            {
                "items": [
                    {
                        "metric": "net_income",
                        "metric_text": "net income",
                        "basis": "gaap",
                        "period": "the fourth quarter",
                        "low": "$1 billion",
                        "high": "$1 billion",
                        "qualifier": "point",
                        "unit": "USD",
                        "evidence": REVENUE_EVIDENCE,
                    }
                ]
            }
        ),
        extractor_version="prompt-v0",
    )
    # A response recorded for the same accession but different text is ignored.
    write_response(
        cache,
        cik=APPLE_CIK,
        accession="0000320193-25-000071",
        text="Some other document text.",
        content=json.dumps(
            {
                "items": [
                    {
                        "metric": "gross_margin",
                        "metric_text": "gross margin",
                        "basis": "gaap",
                        "period": "the fourth quarter",
                        "low": "40%",
                        "high": "41%",
                        "qualifier": "range",
                        "unit": "percent",
                        "evidence": REVENUE_EVIDENCE,
                    }
                ]
            }
        ),
    )

    guidance = _ingest_guidance(cache, text, apple_filings())

    GuidanceSchema.validate(guidance)
    assert guidance.height == 2
    assert guidance["source"].to_list() == ["llm", "regex"]
    assert guidance["metric"].to_list() == ["revenue", "revenue"]
    row = guidance.filter(pl.col("source") == "llm").row(0, named=True)
    assert row["extractor_version"] == PROMPT_VERSION
    assert row["item_no"] == 1
    assert row["period_type"] == "Q"
    assert row["fiscal_year"] == 2025
    assert row["fiscal_quarter"] == 4
    assert row["low"] == 100_000_000_000.0
    assert row["high"] == 105_000_000_000.0
    assert row["evidence"] == REVENUE_EVIDENCE


def test_ingest_guidance_uses_fiscal_month_and_new_york_document_date(tmp_path: Path) -> None:
    cache = RawCache(tmp_path / "cache")
    document_text = SHOP_EVIDENCE
    # 2026-01-01T03:00Z is 2025-12-31 in New York. With Apple's September
    # fiscal year end that is Q1 FY2026, so "next quarter" is Q2 FY2026 (a
    # UTC date or a December fallback would give a different quarter/year).
    acceptance = datetime(2026, 1, 1, 3, 0, 0, tzinfo=UTC)
    text = doubles.filings_text_frame(
        [
            doubles.FilingsTextRow(
                accession="0000320193-26-000001",
                document="aapl-ex991.htm",
                section="unsegmented",
                text=document_text,
                acceptance_ts=acceptance,
                cik=APPLE_CIK,
                doc_type="EX-99.1",
                ts_imputed=True,
            )
        ]
    )
    write_response(
        cache,
        cik=APPLE_CIK,
        accession="0000320193-26-000001",
        text=document_text,
        content=llm_payload(SHOP_EVIDENCE, period="next quarter")
        .replace('"$100 billion"', '"$10 billion"')
        .replace('"$105 billion"', '"$10 billion"'),
    )

    filings = fiscal_filings([(APPLE_CIK, "10-K", date(2024, 9, 28), date(2024, 11, 1))])
    guidance = _ingest_guidance(cache, text, filings)

    GuidanceSchema.validate(guidance)
    row = guidance.filter(pl.col("source") == "llm").row(0, named=True)
    assert row["period_type"] == "Q"
    assert row["fiscal_year"] == 2026
    assert row["fiscal_quarter"] == 2
    assert row["acceptance_ts"] == acceptance
    assert row["ts_imputed"] is True
    assert row["low"] == 10_000_000_000.0
    assert row["high"] == 10_000_000_000.0


def test_ingest_guidance_is_empty_without_ex991_or_matches_or_cache(tmp_path: Path) -> None:
    cache = RawCache(tmp_path / "cache")
    empty_text = doubles.filings_text_frame([])
    empty = _ingest_guidance(cache, empty_text, apple_filings())
    GuidanceSchema.validate(empty)
    assert empty.columns == GUIDANCE_COLUMNS
    assert empty.height == 0

    primary_only = doubles.filings_text_frame(
        [
            doubles.FilingsTextRow(
                accession="0000320193-25-000071",
                document="aapl-20250731.htm",
                section="2.02",
                text=REVENUE_EVIDENCE,
                acceptance_ts=APPLE_ACCEPTANCE,
                cik=APPLE_CIK,
                doc_type="primary",
            )
        ]
    )
    no_ex991 = _ingest_guidance(cache, primary_only, apple_filings())
    GuidanceSchema.validate(no_ex991)
    assert no_ex991.columns == GUIDANCE_COLUMNS
    assert no_ex991.height == 0

    no_guidance = doubles.filings_text_frame(
        [
            doubles.FilingsTextRow(
                accession="0000320193-25-000071",
                document="aapl-20250731ex991.htm",
                section="unsegmented",
                text="Apple reports third quarter results without any outlook.",
                acceptance_ts=APPLE_ACCEPTANCE,
                cik=APPLE_CIK,
                doc_type="EX-99.1",
            )
        ]
    )
    empty_rows = _ingest_guidance(cache, no_guidance, apple_filings())
    GuidanceSchema.validate(empty_rows)
    assert empty_rows.columns == GUIDANCE_COLUMNS
    assert empty_rows.height == 0


def test_build_from_raw_derives_both_sources_from_a_cache_and_the_stored_text(
    tmp_path: Path,
) -> None:
    cache_root = tmp_path / "cache"
    shutil.copytree(FIXTURE_RAW, cache_root)
    document_dir = (
        cache_root
        / "raw"
        / "documents"
        / APPLE_CIK
        / "0000320193-25-000077__a8-kex991q4202509272025.htm"
    )
    document_files = sorted(document_dir.glob("*.htm"))
    assert document_files
    html = (
        "<html><body>"
        "<p>Apple reports fourth quarter results.</p>"
        "<p>The Company expects first quarter revenue between $105 billion and "
        "$110 billion for the first quarter of fiscal 2026.</p>"
        "</body></html>"
    )
    document_files[0].write_text(html, encoding="utf-8")
    cleaned = html_to_text(html).strip()
    evidence = (
        "The Company expects first quarter revenue between $105 billion and $110 billion "
        "for the first quarter of fiscal 2026."
    )
    assert evidence in cleaned
    cache = RawCache(cache_root)
    write_response(
        cache,
        cik=APPLE_CIK,
        accession="0000320193-25-000077",
        text=cleaned,
        content=json.dumps(
            {
                "items": [
                    {
                        "metric": "revenue",
                        "metric_text": "revenue",
                        "basis": "gaap",
                        "period": "the first quarter of fiscal 2026",
                        "low": "$105 billion",
                        "high": "$110 billion",
                        "qualifier": "range",
                        "unit": "USD",
                        "evidence": evidence,
                    }
                ]
            }
        ),
    )

    db = build_from_raw(cache_root, tmp_path / "out")

    info = json.loads((tmp_path / "out" / BUILD_INFO_NAME).read_text(encoding="utf-8"))
    assert info["tables"]["raw.guidance"] == 10
    assert info["tables"]["main.guidance_pit"] == 10
    con = duckdb.connect(str(db))
    try:
        con.execute("SET TimeZone='UTC'")
        rows = con.execute(
            """
            select source, extractor_version, acceptance_ts, ts_imputed,
                   period_type, fiscal_year, fiscal_quarter, low, high,
                   evidence, metric
            from main.guidance_pit
            where accession = '0000320193-25-000077'
            order by source
            """
        ).fetchall()
        assert rows == [
            (
                "llm",
                PROMPT_VERSION,
                datetime(2025, 10, 30, 20, 30, 35, tzinfo=UTC),
                False,
                "Q",
                2026,
                1,
                105_000_000_000.0,
                110_000_000_000.0,
                evidence,
                "revenue",
            ),
            (
                "regex",
                REGEX_VERSION,
                datetime(2025, 10, 30, 20, 30, 35, tzinfo=UTC),
                False,
                "Q",
                2026,
                1,
                105_000_000_000.0,
                110_000_000_000.0,
                evidence,
                "revenue",
            ),
        ]
        tickers = con.execute("select distinct ticker from main.guidance_pit").fetchall()
        assert sorted(tickers) == [("AAPL",), ("SHOP",)]
        text_rows = con.execute(
            "select text from main.filings_text "
            "where accession = '0000320193-25-000077' and doc_type = 'EX-99.1'"
        ).fetchall()
        assert any(evidence in row[0] for row in text_rows)
        distinct_docs = con.execute("select count(distinct document) from raw.guidance").fetchone()
        assert distinct_docs == (3,)
    finally:
        con.close()


# --- dbt model, schema/singular tests and the future-input control -----------


@dataclass(frozen=True)
class DbtBuild:
    db: Path
    target: Path
    result: dbtRunnerResult


def run_dbt(db_path: Path, target_path: Path, *args: str) -> dbtRunnerResult:
    import os

    os.environ["EDGARPIT_DB"] = str(db_path)
    runner = dbtRunner()
    return runner.invoke(
        [
            "build",
            "--project-dir",
            str(TRANSFORM_DIR),
            "--profiles-dir",
            str(TRANSFORM_DIR),
            "--target",
            "fixtures",
            "--target-path",
            str(target_path),
            *args,
        ]
    )


def query(db_path: Path, sql: str, params: list[object] | None = None) -> list[tuple[object, ...]]:
    con = duckdb.connect(str(db_path))
    try:
        con.execute("SET TimeZone='UTC'")
        return con.execute(sql, params or []).fetchall()
    finally:
        con.close()


def staging_columns(table: str) -> list[str]:
    with (STAGING_DIR / f"{table}.csv").open(encoding="utf-8", newline="") as handle:
        return next(csv.reader(handle))


@pytest.fixture(scope="module")
def staging_build(tmp_path_factory: pytest.TempPathFactory) -> DbtBuild:
    out_dir = tmp_path_factory.mktemp("guidance-staging-db")
    target = tmp_path_factory.mktemp("guidance-staging-target")
    db_path = create_dev_db(out_dir)
    return DbtBuild(db_path, target, run_dbt(db_path, target))


def test_dbt_build_passes_with_guidance_tables(staging_build: DbtBuild) -> None:
    assert staging_build.result.success, staging_build.result.exception
    columns = [
        str(row[0])
        for row in query(
            staging_build.db,
            "select column_name from information_schema.columns "
            "where table_schema = 'main' and table_name = 'guidance_pit' "
            "order by ordinal_position",
        )
    ]
    assert columns == [*GUIDANCE_COLUMNS, "ticker"]
    rows = query(
        staging_build.db,
        "select acceptance_ts, ts_imputed, source, item_no, metric, low, high, ticker "
        "from main.guidance_pit order by source, item_no",
    )
    assert len(rows) == 4
    assert {row[2] for row in rows} == {"llm", "regex"}
    assert {row[7] for row in rows} == {"AAPL"}
    raw = query(
        staging_build.db,
        "select acceptance_ts, ts_imputed, source, item_no, metric, low, high "
        "from raw.guidance order by source, item_no",
    )
    assert rows == [(*row, "AAPL") for row in raw]
    assert query(
        staging_build.db,
        "select count(*) from main.guidance_pit where acceptance_ts <> "
        "(select acceptance_ts from raw.filings "
        "where raw.filings.accession = guidance_pit.accession)",
    ) == [(0,)]


def test_dbt_guidance_pit_keeps_a_null_ticker_outside_the_universe(tmp_path: Path) -> None:
    staging = tmp_path / "staging"
    shutil.copytree(STAGING_DIR, staging)
    with (staging / "guidance.csv").open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    for row in rows:
        row["cik"] = "0000000001"
    with (staging / "guidance.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=staging_columns("guidance"), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)

    db = create_dev_db(tmp_path / "out", staging_dir=staging)
    result = run_dbt(db, tmp_path / "target")

    assert result.success, result.exception
    assert query(db, "select distinct ticker from main.guidance_pit") == [(None,)]
    assert query(db, "select count(*) from main.guidance_pit") == [(4,)]


def test_injected_future_guidance_fails_the_no_lookahead_test(tmp_path: Path) -> None:
    db = create_dev_db(tmp_path / "out")
    target = tmp_path / "target"
    result = run_dbt(db, target, "--vars", "{inject_future_guidance: true}")

    assert result.success is False
    run_results = json.loads((target / "run_results.json").read_text(encoding="utf-8"))
    failed = {node["unique_id"] for node in run_results["results"] if node["status"] == "fail"}
    assert failed == {"test.edgarpit.assert_guidance_no_lookahead"}
    assert query(db, "select count(*) from main.guidance_pit") == [(5,)]
    lookahead = query(
        db,
        """
        select count(*)
        from main.guidance_pit as guidance
        join raw.filings as filings on filings.accession = guidance.accession
        where guidance.acceptance_ts > filings.acceptance_ts
        """,
    )
    assert lookahead == [(1,)]


def test_dbt_guidance_tests_catch_contract_violations(tmp_path: Path) -> None:
    db = create_dev_db(tmp_path / "out")
    con = duckdb.connect(str(db))
    try:
        con.execute("SET TimeZone='UTC'")
        con.execute(
            "update raw.guidance set acceptance_ts = acceptance_ts + interval '1 day', "
            "low = 110000000000.0, high = 100000000000.0 where source = 'llm'"
        )
        con.execute(
            "update raw.guidance set fiscal_quarter = null "
            "where source = 'regex' and metric = 'revenue'"
        )
        con.execute(
            "update raw.guidance set source = 'human' where source = 'regex' and item_no = 3"
        )
        con.execute("update raw.guidance set currency = 'USD' where unit = 'percent'")
        con.execute("update raw.guidance set evidence = '' where source = 'human'")
        con.execute("insert into raw.guidance select * from raw.guidance where source = 'llm'")
    finally:
        con.close()

    target = tmp_path / "target"
    result = run_dbt(db, target)

    assert result.success is False
    run_results = json.loads((target / "run_results.json").read_text(encoding="utf-8"))
    failed = {
        node["unique_id"].split(".")[2]
        for node in run_results["results"]
        if node["status"] == "fail"
    }
    expected = {
        "unique_combination_of_columns_guidance_pit_accession__document__source__item_no",
        "accepted_values_guidance_pit_source__llm__regex",
        "assert_guidance_low_le_high",
        "assert_guidance_fiscal_quarter_matches_period_type",
        "assert_guidance_no_lookahead",
        "assert_guidance_currency_matches_unit",
        "assert_guidance_evidence_length",
    }
    assert expected <= failed
