"""Tests for ``edgarpit guidance/run.py``: release selection and ``extract-guidance``."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

import duckdb
import httpx
import polars as pl
import pytest
import respx
from typer.testing import CliRunner

from edgarpit.cli import app
from edgarpit.config import Settings
from edgarpit.guidance import llm_extract, regex_extract
from edgarpit.guidance.llm_extract import (
    PROMPT_VERSION,
    DocContext,
    ExtractStats,
    build_messages,
)
from edgarpit.guidance.run import (
    ExtractRunReport,
    PressRelease,
    doc_context,
    document_date,
    extract_guidance,
    fiscal_year_end_month,
    fiscal_year_end_months_from_filings,
    press_releases_from_filings_text,
)
from edgarpit.llm.provider import LLMAllowanceExhaustedError, LLMProvider, request_key
from edgarpit.rawcache import RawCache
from edgarpit.schemas import duckdb_ddl

RUNNER = CliRunner()

APPLE_CIK = "0000320193"
SHOP_CIK = "0001594805"
APPLE_Q3_8K = "0000320193-25-000071"
APPLE_Q4_8K = "0000320193-25-000077"
APPLE_NON_202_8K = "0000320193-25-000099"
SHOP_8K = "0001594805-26-000001"

APPLE_Q3_ACCEPTANCE = datetime(2025, 7, 31, 20, 30, 25, tzinfo=UTC)
APPLE_Q4_ACCEPTANCE = datetime(2025, 10, 30, 20, 30, 35, tzinfo=UTC)
SHOP_ACCEPTANCE = datetime(2026, 1, 1, 3, 0, 0, tzinfo=UTC)

APPLE_Q3_TEXT = (
    "Apple reports third quarter results.\n"
    "The Company expects fourth quarter revenue between $100 billion and $105 billion."
)
APPLE_Q4_TEXT = (
    "The company projects capital expenditures of approximately $1.2 billion for fiscal 2026."
)
NON_202_TEXT = (
    "Apple reports results.\n"
    "The Company expects fourth quarter revenue between $90 billion and $95 billion."
)
SHOP_FIRST_SECTION = (
    "Shopify announces results.\nThe Company expects next quarter revenue of $10 billion."
)
SHOP_SECOND_SECTION = (
    "The Company expects fourth quarter revenue between $20 billion and $25 billion."
)


def insert_rows(
    con: duckdb.DuckDBPyConnection,
    table: str,
    columns: tuple[str, ...],
    rows: Iterable[tuple[object, ...]],
) -> None:
    placeholders = ", ".join("?" for _ in columns)
    sql = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})"
    values = list(rows)
    if values:
        con.executemany(sql, values)


def build_database(
    path: Path,
    *,
    filings: list[tuple[object, ...]] | None = None,
    events: list[tuple[object, ...]] | None = None,
    text_rows: list[tuple[object, ...]] | None = None,
) -> Path:
    con = duckdb.connect(str(path))
    try:
        con.execute("SET TimeZone='UTC'")
        con.execute("CREATE SCHEMA raw")
        con.execute(duckdb_ddl("filings"))
        con.execute(duckdb_ddl("events_8k", schema="main"))
        con.execute(duckdb_ddl("filings_text", schema="main"))
        insert_rows(
            con,
            "raw.filings",
            (
                "cik",
                "accession",
                "form",
                "filing_date",
                "report_date",
                "acceptance_ts",
                "ts_imputed",
            ),
            filings
            if filings is not None
            else [
                (
                    APPLE_CIK,
                    "0000320193-24-000123",
                    "10-K",
                    date(2024, 11, 1),
                    date(2024, 9, 28),
                    datetime(2024, 11, 1, 10, 1, 36, tzinfo=UTC),
                    False,
                ),
                (
                    APPLE_CIK,
                    APPLE_Q3_8K,
                    "8-K",
                    date(2025, 7, 31),
                    date(2025, 7, 31),
                    APPLE_Q3_ACCEPTANCE,
                    False,
                ),
                (
                    APPLE_CIK,
                    APPLE_Q4_8K,
                    "8-K",
                    date(2025, 10, 30),
                    date(2025, 10, 30),
                    APPLE_Q4_ACCEPTANCE,
                    False,
                ),
                (
                    APPLE_CIK,
                    APPLE_NON_202_8K,
                    "8-K",
                    date(2025, 12, 1),
                    date(2025, 12, 1),
                    datetime(2025, 12, 1, 12, 0, 0, tzinfo=UTC),
                    False,
                ),
                (
                    SHOP_CIK,
                    "0001594805-25-000012",
                    "10-K",
                    date(2025, 2, 11),
                    date(2024, 12, 31),
                    datetime(2025, 2, 11, 12, 2, 46, tzinfo=UTC),
                    False,
                ),
                (
                    SHOP_CIK,
                    SHOP_8K,
                    "8-K",
                    date(2026, 1, 1),
                    date(2025, 12, 31),
                    SHOP_ACCEPTANCE,
                    False,
                ),
            ],
        )
        insert_rows(
            con,
            "main.events_8k",
            ("cik", "accession", "form", "acceptance_ts", "ts_imputed", "item_code", "item_label"),
            events
            if events is not None
            else [
                (APPLE_CIK, APPLE_Q3_8K, "8-K", APPLE_Q3_ACCEPTANCE, False, "2.02", "unknown"),
                (APPLE_CIK, APPLE_Q4_8K, "8-K", APPLE_Q4_ACCEPTANCE, False, "2.02", "unknown"),
                (
                    APPLE_CIK,
                    APPLE_NON_202_8K,
                    "8-K",
                    datetime(2025, 12, 1, 12, 0, 0, tzinfo=UTC),
                    False,
                    "9.01",
                    "unknown",
                ),
                (SHOP_CIK, SHOP_8K, "8-K", SHOP_ACCEPTANCE, False, "2.02", "unknown"),
            ],
        )
        insert_rows(
            con,
            "main.filings_text",
            (
                "cik",
                "accession",
                "acceptance_ts",
                "ts_imputed",
                "document",
                "doc_type",
                "section",
                "section_order",
                "text",
                "sha256",
                "char_count",
            ),
            text_rows
            if text_rows is not None
            else [
                (
                    APPLE_CIK,
                    APPLE_Q3_8K,
                    APPLE_Q3_ACCEPTANCE,
                    False,
                    "aapl-20250731.htm",
                    "primary",
                    "2.02",
                    1,
                    "Item 2.02\n\n" + APPLE_Q3_TEXT,
                    "0" * 64,
                    len("Item 2.02\n\n" + APPLE_Q3_TEXT),
                ),
                (
                    APPLE_CIK,
                    APPLE_Q3_8K,
                    APPLE_Q3_ACCEPTANCE,
                    False,
                    "aapl-20250731ex991.htm",
                    "EX-99.1",
                    "unsegmented",
                    1,
                    APPLE_Q3_TEXT,
                    "0" * 64,
                    len(APPLE_Q3_TEXT),
                ),
                (
                    APPLE_CIK,
                    APPLE_Q4_8K,
                    APPLE_Q4_ACCEPTANCE,
                    False,
                    "a8kex991q42025.htm",
                    "EX-99.1",
                    "unsegmented",
                    1,
                    APPLE_Q4_TEXT,
                    "0" * 64,
                    len(APPLE_Q4_TEXT),
                ),
                (
                    APPLE_CIK,
                    APPLE_NON_202_8K,
                    datetime(2025, 12, 1, 12, 0, 0, tzinfo=UTC),
                    False,
                    "non202ex991.htm",
                    "EX-99.1",
                    "unsegmented",
                    1,
                    NON_202_TEXT,
                    "0" * 64,
                    len(NON_202_TEXT),
                ),
                # The sections are inserted out of order to prove the query
                # joins them by section_order.
                (
                    SHOP_CIK,
                    SHOP_8K,
                    SHOP_ACCEPTANCE,
                    False,
                    "shop-ex991.htm",
                    "EX-99.1",
                    "unsegmented",
                    2,
                    SHOP_SECOND_SECTION,
                    "0" * 64,
                    len(SHOP_SECOND_SECTION),
                ),
                (
                    SHOP_CIK,
                    SHOP_8K,
                    SHOP_ACCEPTANCE,
                    False,
                    "shop-ex991.htm",
                    "EX-99.1",
                    "unsegmented",
                    1,
                    SHOP_FIRST_SECTION,
                    "0" * 64,
                    len(SHOP_FIRST_SECTION),
                ),
            ],
        )
    finally:
        con.close()
    return path


@pytest.fixture()
def database(tmp_path: Path) -> Path:
    return build_database(tmp_path / "edgarpit.duckdb")


def stored_response(content: str, *, finish_reason: str = "stop") -> bytes:
    return json.dumps(
        {
            "content": content,
            "finish_reason": finish_reason,
            "prompt_tokens": 100,
            "completion_tokens": 50,
        }
    ).encode("utf-8")


def write_recording(
    data_dir: Path,
    cik: str,
    accession: str,
    text: str,
    content: str,
    *,
    extractor_version: str = PROMPT_VERSION,
    finish_reason: str = "stop",
) -> str:
    cache = RawCache(data_dir)
    key = request_key(
        build_messages(text),
        accession=accession,
        extractor_version=extractor_version,
    )
    cache.write(
        "llm",
        cik,
        key,
        stored_response(content, finish_reason=finish_reason),
        url="https://llm.example/v1/chat/completions",
        http_status=200,
    )
    return key


def revenue_item(evidence: str, *, period: str = "the fourth quarter") -> dict[str, Any]:
    return {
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


APPLE_Q3_EVIDENCE = (
    "The Company expects fourth quarter revenue between $100 billion and $105 billion."
)
APPLE_Q4_EVIDENCE = (
    "The company projects capital expenditures of approximately $1.2 billion for fiscal 2026."
)
SHOP_EVIDENCE = "The Company expects next quarter revenue of $10 billion."


def recorded_content_for_all_documents() -> dict[str, str]:
    return {
        APPLE_Q3_8K: json.dumps(
            {
                "items": [
                    revenue_item(APPLE_Q3_EVIDENCE),
                    revenue_item("A fabricated sentence that is not in the document."),
                    {"metric": "not_a_metric", "evidence": APPLE_Q3_EVIDENCE},
                ]
            }
        ),
        APPLE_Q4_8K: json.dumps(
            {
                "items": [
                    {
                        "metric": "capex",
                        "metric_text": "capital expenditures",
                        "basis": "gaap",
                        "period": "fiscal 2026",
                        "low": "$1.2 billion",
                        "high": None,
                        "qualifier": "approximately",
                        "unit": "USD",
                        "evidence": APPLE_Q4_EVIDENCE,
                    }
                ]
            }
        ),
        SHOP_8K: json.dumps(
            {
                "items": [
                    {
                        "metric": "revenue",
                        "metric_text": "revenue",
                        "basis": "gaap",
                        "period": "next quarter",
                        "low": "$10 billion",
                        "high": "$10 billion",
                        "qualifier": "point",
                        "unit": "USD",
                        "evidence": SHOP_EVIDENCE,
                    }
                ]
            }
        ),
    }


def write_all_recordings(data_dir: Path) -> None:
    cache = RawCache(data_dir)
    for accession, cik, text, content in (
        (APPLE_Q3_8K, APPLE_CIK, APPLE_Q3_TEXT, recorded_content_for_all_documents()[APPLE_Q3_8K]),
        (APPLE_Q4_8K, APPLE_CIK, APPLE_Q4_TEXT, recorded_content_for_all_documents()[APPLE_Q4_8K]),
        (
            SHOP_8K,
            SHOP_CIK,
            SHOP_FIRST_SECTION + "\n\n" + SHOP_SECOND_SECTION,
            recorded_content_for_all_documents()[SHOP_8K],
        ),
    ):
        key = request_key(
            build_messages(text),
            accession=accession,
            extractor_version=PROMPT_VERSION,
        )
        cache.write(
            "llm",
            cik,
            key,
            stored_response(content),
            url="https://llm.example/v1/chat/completions",
            http_status=200,
        )


# --- selection, filtering and the regex dry run -----------------------------


def test_regex_dry_run_selects_item_202_press_releases_only(database: Path, tmp_path: Path) -> None:
    report = extract_guidance(database, tmp_path / "no-cache", source="regex", mode="recorded")

    assert report == ExtractRunReport(
        documents=3, requests=0, cached=0, items=4, dropped=0, failures=0
    )


def test_regex_dry_run_never_constructs_a_provider(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*args: object, **kwargs: object) -> object:
        raise AssertionError("regex dry run must not construct a provider")

    monkeypatch.setattr("edgarpit.guidance.run.LLMProvider", explode)
    report = extract_guidance(database, tmp_path / "no-cache", source="regex")

    assert report.documents == 3
    assert report.items == 4
    assert report.requests == 0
    assert report.cached == 0
    assert report.failures == 0


def test_filters_since_limit_and_accessions(database: Path, tmp_path: Path) -> None:
    data = tmp_path / "cache"
    since = extract_guidance(database, data, source="regex", since=date(2025, 10, 30))
    assert since.documents == 2
    assert since.items == 3

    limited = extract_guidance(database, data, source="regex", limit=1)
    assert limited.documents == 1
    assert limited.items == 1

    only_shop = extract_guidance(database, data, source="regex", accessions=[SHOP_8K])
    assert only_shop.documents == 1
    assert only_shop.items == 2

    missing = extract_guidance(database, data, source="regex", accessions=["0000320193-99-999999"])
    assert missing == ExtractRunReport()

    # An empty accession list selects nothing and needs no database.
    empty = extract_guidance(tmp_path / "missing.duckdb", data, source="llm", accessions=[])
    assert empty == ExtractRunReport()


def test_limit_zero_and_future_since_select_nothing(database: Path, tmp_path: Path) -> None:
    assert extract_guidance(database, tmp_path, source="regex", limit=0) == ExtractRunReport()
    future = extract_guidance(database, tmp_path, source="regex", since=date(2030, 1, 1))
    assert future == ExtractRunReport()


def test_selected_documents_use_new_york_document_date_and_fiscal_month(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contexts: list[DocContext] = []

    class RecordingProvider:
        def __init__(self, settings: Any, *, cache: Any, mode: str = "recorded") -> None:
            self.mode = mode

        def complete(self, *args: object, **kwargs: object) -> Any:
            raise AssertionError("recorded mode must not call complete without a cache hit")

    def fake_extract(
        text: str, ctx: DocContext, provider: Any
    ) -> tuple[pl.DataFrame, ExtractStats]:
        contexts.append(ctx)
        return regex_extract.extract_regex("no guidance here", ctx), ExtractStats()

    monkeypatch.setattr("edgarpit.guidance.run.LLMProvider", RecordingProvider)
    monkeypatch.setattr(llm_extract, "extract_llm", fake_extract)
    extract_guidance(database, tmp_path / "cache", source="llm", mode="recorded")

    assert [ctx.accession for ctx in contexts] == [APPLE_Q3_8K, APPLE_Q4_8K, SHOP_8K]
    assert contexts[0].fiscal_year_end_month == 9
    assert contexts[0].document_date == date(2025, 7, 31)
    assert contexts[1].fiscal_year_end_month == 9
    assert contexts[2].fiscal_year_end_month == 12
    # 2026-01-01T03:00Z is 2025-12-31 in New York.
    assert contexts[2].document_date == date(2025, 12, 31)


def test_sections_of_one_document_are_joined_in_section_order(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, str] = {}

    class StubProvider:
        def __init__(self, settings: Any, *, cache: Any, mode: str = "recorded") -> None:
            pass

        def complete(self, *args: object, **kwargs: object) -> Any:
            raise AssertionError("not expected")

    def fake_extract(
        text: str, ctx: DocContext, provider: Any
    ) -> tuple[pl.DataFrame, ExtractStats]:
        seen[ctx.accession] = text
        return regex_extract.extract_regex("no guidance here", ctx), ExtractStats()

    monkeypatch.setattr("edgarpit.guidance.run.LLMProvider", StubProvider)
    monkeypatch.setattr(llm_extract, "extract_llm", fake_extract)
    extract_guidance(database, tmp_path / "cache", source="llm", accessions=[SHOP_8K])

    assert seen[SHOP_8K] == SHOP_FIRST_SECTION + "\n\n" + SHOP_SECOND_SECTION


# --- llm source: recorded, missing, live ------------------------------------


def test_recorded_mode_replays_cache_and_counts_items_and_drops(
    database: Path, tmp_path: Path
) -> None:
    data = tmp_path / "cache"
    write_all_recordings(data)

    report = extract_guidance(database, data, source="llm", mode="recorded")

    assert report == ExtractRunReport(
        documents=3, requests=0, cached=3, items=3, dropped=2, failures=0
    )


def test_recorded_mode_counts_missing_responses_as_failures(database: Path, tmp_path: Path) -> None:
    data = tmp_path / "cache"
    write_recording(
        data,
        APPLE_CIK,
        APPLE_Q3_8K,
        APPLE_Q3_TEXT,
        json.dumps({"items": [revenue_item(APPLE_Q3_EVIDENCE)]}),
    )

    report = extract_guidance(database, data, source="llm", mode="recorded")

    assert report.documents == 3
    assert report.requests == 0
    assert report.cached == 1
    assert report.items == 1
    assert report.failures == 2


def test_record_mode_without_live_settings_counts_no_requests(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("edgarpit.guidance.run.LLMProvider", LLMProvider)

    report = extract_guidance(
        database,
        tmp_path / "cache",
        source="llm",
        mode="record",
        accessions=[APPLE_Q3_8K],
    )

    assert report.documents == 1
    assert report.requests == 0
    assert report.cached == 0
    assert report.items == 0
    assert report.failures == 1


def test_malformed_cached_content_counts_cached_and_failed(database: Path, tmp_path: Path) -> None:
    data = tmp_path / "cache"
    write_recording(data, APPLE_CIK, APPLE_Q3_8K, APPLE_Q3_TEXT, "not valid JSON")

    report = extract_guidance(
        database, data, source="llm", mode="recorded", accessions=[APPLE_Q3_8K]
    )

    assert report.documents == 1
    assert report.cached == 1
    assert report.requests == 0
    assert report.items == 0
    assert report.failures == 1


def test_recorded_mode_ignores_a_response_from_another_prompt_version(
    database: Path, tmp_path: Path
) -> None:
    data = tmp_path / "cache"
    write_recording(
        data,
        APPLE_CIK,
        APPLE_Q3_8K,
        APPLE_Q3_TEXT,
        json.dumps({"items": [revenue_item(APPLE_Q3_EVIDENCE)]}),
        extractor_version="prompt-v0",
    )

    report = extract_guidance(
        database, data, source="llm", mode="recorded", accessions=[APPLE_Q3_8K]
    )

    assert report.documents == 1
    assert report.cached == 0
    assert report.requests == 0
    assert report.items == 0
    assert report.failures == 1


def test_recorded_mode_ignores_a_response_for_another_text(database: Path, tmp_path: Path) -> None:
    data = tmp_path / "cache"
    write_recording(
        data,
        APPLE_CIK,
        APPLE_Q3_8K,
        "A different document text.",
        json.dumps({"items": [revenue_item(APPLE_Q3_EVIDENCE)]}),
    )

    report = extract_guidance(
        database, data, source="llm", mode="recorded", accessions=[APPLE_Q3_8K]
    )

    assert report.documents == 1
    assert report.failures == 1
    assert report.items == 0


def test_live_mode_calls_respx_and_reuses_the_cache(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "cache"
    base_url = "https://llm.example/v1"
    monkeypatch.setenv("LLM_BASE_URL", base_url)
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_API_KEY", "sk-test-secret")
    content = json.dumps({"items": [revenue_item(APPLE_Q3_EVIDENCE)]})
    response_body = {
        "id": "chatcmpl-test",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50},
    }
    with respx.mock(base_url=base_url, assert_all_called=True) as router:
        route = router.post("/chat/completions").mock(
            return_value=httpx.Response(200, json=response_body)
        )
        first = extract_guidance(
            database,
            data,
            source="llm",
            mode="live",
            accessions=[APPLE_Q3_8K],
        )
        assert first == ExtractRunReport(
            documents=1, requests=1, cached=0, items=1, dropped=0, failures=0
        )
        assert route.call_count == 1
        payload = json.loads(route.calls[0].request.content)
        assert payload["model"] == "test-model"
        assert payload["messages"][0]["role"] == "system"
        assert payload["response_format"] == {"type": "json_object"}

        second = extract_guidance(
            database,
            data,
            source="llm",
            mode="live",
            accessions=[APPLE_Q3_8K],
        )
        assert second == ExtractRunReport(
            documents=1, requests=0, cached=1, items=1, dropped=0, failures=0
        )
        assert route.call_count == 1

    cache = RawCache(data)
    key = request_key(
        build_messages(APPLE_Q3_TEXT),
        accession=APPLE_Q3_8K,
        extractor_version=PROMPT_VERSION,
    )
    assert cache.latest("llm", APPLE_CIK, key) is not None


def test_live_mode_provider_error_counts_a_failure_and_keeps_going(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "cache"
    base_url = "https://llm.example/v1"
    monkeypatch.setenv("LLM_BASE_URL", base_url)
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_API_KEY", "sk-test-secret")
    with respx.mock(base_url=base_url, assert_all_called=True) as router:
        router.post("/chat/completions").mock(return_value=httpx.Response(400, json={}))
        report = extract_guidance(
            database, data, source="llm", mode="live", accessions=[APPLE_Q3_8K]
        )

    assert report.documents == 1
    assert report.requests == 1
    assert report.cached == 0
    assert report.failures == 1


def test_live_mode_non_stop_finish_reason_fails_that_document_and_keeps_going(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "cache"
    base_url = "https://llm.example/v1"
    monkeypatch.setenv("LLM_BASE_URL", base_url)
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_API_KEY", "sk-test-secret")
    content = json.dumps({"items": []})
    truncated = {
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "length",
            }
        ]
    }
    completed = {
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ]
    }
    with respx.mock(base_url=base_url, assert_all_called=True) as router:
        route = router.post("/chat/completions").mock(
            side_effect=[
                httpx.Response(200, json=truncated),
                httpx.Response(200, json=completed),
            ]
        )
        report = extract_guidance(
            database, data, source="llm", mode="live", accessions=[APPLE_Q3_8K, APPLE_Q4_8K]
        )

    assert report == ExtractRunReport(
        documents=2, requests=2, cached=0, items=0, dropped=0, failures=1
    )
    assert route.call_count == 2
    assert len(RawCache(data).manifest_rows()) == 1


def test_recorded_mode_reports_a_non_stop_cached_response_as_a_failure(
    database: Path, tmp_path: Path
) -> None:
    data = tmp_path / "cache"
    write_recording(
        data,
        APPLE_CIK,
        APPLE_Q3_8K,
        APPLE_Q3_TEXT,
        json.dumps({"items": [revenue_item(APPLE_Q3_EVIDENCE)]}),
        finish_reason="length",
    )

    report = extract_guidance(
        database, data, source="llm", mode="recorded", accessions=[APPLE_Q3_8K]
    )

    assert report == ExtractRunReport(
        documents=1, requests=0, cached=1, items=0, dropped=0, failures=1
    )


def test_live_mode_allowance_exhausted_stops_the_run_and_keeps_recordings(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "cache"
    base_url = "https://llm.example/v1"
    monkeypatch.setenv("LLM_BASE_URL", base_url)
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_API_KEY", "sk-test-secret")
    content = json.dumps({"items": [revenue_item(APPLE_Q3_EVIDENCE)]})
    completed = {
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ]
    }
    calls = 0

    def handle(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, json=completed)
        return httpx.Response(429, headers={"Retry-After": "0"})

    with respx.mock(base_url=base_url, assert_all_called=True) as router:
        route = router.post("/chat/completions").mock(side_effect=handle)
        with pytest.raises(LLMAllowanceExhaustedError) as stopped:
            extract_guidance(database, data, source="llm", mode="live")

    message = str(stopped.value)
    assert "LLM allowance exhausted" in message
    assert "stopped at document 2 of 3" in message
    assert "1 recorded" in message
    assert "0 cached" in message
    assert "1 items" in message
    assert "1 failures" in message
    # First document: one request; second: one short 429 retry; third: never sent.
    assert route.call_count == 3
    assert len(RawCache(data).manifest_rows()) == 1


def test_cli_extract_guidance_live_reports_allowance_exhaustion(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "cache"
    base_url = "https://llm.example/v1"
    monkeypatch.setenv("LLM_BASE_URL", base_url)
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_API_KEY", "sk-test-secret")
    with respx.mock(base_url=base_url, assert_all_called=True) as router:
        router.post("/chat/completions").mock(
            return_value=httpx.Response(429, headers={"Retry-After": "0"})
        )
        result = RUNNER.invoke(
            app,
            [
                "extract-guidance",
                "--db",
                str(database),
                "--data",
                str(data),
                "--source",
                "llm",
                "--mode",
                "live",
                "--since",
                "2025-07-30",
                "--limit",
                "1",
            ],
        )

    assert result.exit_code == 1
    assert "error: LLM allowance exhausted" in result.stderr
    assert "stopped at document 1 of 1" in result.stderr


# --- validation and CLI ------------------------------------------------------


def test_invalid_arguments_raise_value_error(database: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="source"):
        extract_guidance(database, tmp_path, source=cast(Any, "human"))
    with pytest.raises(ValueError, match="mode"):
        extract_guidance(database, tmp_path, source="llm", mode=cast(Any, "live-ish"))
    with pytest.raises(ValueError, match="limit"):
        extract_guidance(database, tmp_path, source="llm", limit=-1)
    with pytest.raises(ValueError, match="since"):
        extract_guidance(database, tmp_path, source="llm", since=cast(Any, "2025-01-01"))
    with pytest.raises(ValueError, match="accession"):
        extract_guidance(database, tmp_path, source="llm", accessions=["not-an-accession"])


def test_missing_tables_raise_value_error_and_missing_db_raises_duckdb_error(
    tmp_path: Path,
) -> None:
    empty_db = tmp_path / "empty.duckdb"
    duckdb.connect(str(empty_db)).close()
    with pytest.raises(ValueError, match=r"main\.filings_text"):
        extract_guidance(empty_db, tmp_path, source="regex")
    with pytest.raises(duckdb.Error):
        extract_guidance(tmp_path / "missing.duckdb", tmp_path, source="regex")


def test_cli_extract_guidance_regex_and_recorded(database: Path, tmp_path: Path) -> None:
    regex_result = RUNNER.invoke(
        app,
        [
            "extract-guidance",
            "--db",
            str(database),
            "--data",
            str(tmp_path / "unused"),
            "--source",
            "regex",
        ],
    )
    assert regex_result.exit_code == 0, regex_result.output
    for line in (
        "documents: 3",
        "requests: 0",
        "cached: 0",
        "items: 4",
        "dropped: 0",
        "failures: 0",
    ):
        assert line in regex_result.stdout

    data = tmp_path / "cache"
    write_all_recordings(data)
    recorded_result = RUNNER.invoke(
        app,
        [
            "extract-guidance",
            "--db",
            str(database),
            "--data",
            str(data),
            "--source",
            "llm",
            "--since",
            "2025-07-31",
            "--limit",
            "2",
        ],
    )
    assert recorded_result.exit_code == 0, recorded_result.output
    for line in ("documents: 2", "requests: 0", "cached: 2", "items: 2", "failures: 0"):
        assert line in recorded_result.stdout


def test_cli_extract_guidance_live_uses_respx_and_records_cache(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "cache"
    base_url = "https://llm.example/v1"
    monkeypatch.setenv("LLM_BASE_URL", base_url)
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_API_KEY", "sk-test-secret")
    content = json.dumps(
        {
            "items": [
                {
                    "metric": "capex",
                    "metric_text": "capital expenditures",
                    "basis": "gaap",
                    "period": "fiscal 2026",
                    "low": "$1.2 billion",
                    "high": None,
                    "qualifier": "approximately",
                    "unit": "USD",
                    "evidence": APPLE_Q4_EVIDENCE,
                }
            ]
        }
    )
    response_body = {
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ]
    }
    with respx.mock(base_url=base_url, assert_all_called=True) as router:
        route = router.post("/chat/completions").mock(
            return_value=httpx.Response(200, json=response_body)
        )
        result = RUNNER.invoke(
            app,
            [
                "extract-guidance",
                "--db",
                str(database),
                "--data",
                str(data),
                "--source",
                "llm",
                "--mode",
                "live",
                "--since",
                "2025-10-30",
                "--limit",
                "1",
            ],
        )
        assert result.exit_code == 0, result.output
        for line in ("documents: 1", "requests: 1", "cached: 0", "items: 1", "failures: 0"):
            assert line in result.stdout
        assert route.call_count == 1

        again = RUNNER.invoke(
            app,
            [
                "extract-guidance",
                "--db",
                str(database),
                "--data",
                str(data),
                "--source",
                "llm",
                "--mode",
                "recorded",
                "--since",
                "2025-10-30",
                "--limit",
                "1",
            ],
        )
        assert again.exit_code == 0, again.output
        for line in ("documents: 1", "requests: 0", "cached: 1", "items: 1", "failures: 0"):
            assert line in again.stdout
        assert route.call_count == 1


def test_cli_extract_guidance_usage_error_for_bad_since(database: Path, tmp_path: Path) -> None:
    result = RUNNER.invoke(
        app,
        [
            "extract-guidance",
            "--db",
            str(database),
            "--data",
            str(tmp_path),
            "--source",
            "regex",
            "--since",
            "31-07-2025",
        ],
    )
    assert result.exit_code == 2
    assert "YYYY-MM-DD" in result.stderr


# --- Fiscal-calendar, document-date and frame helpers ------------------------


def test_fiscal_year_end_month_is_modal_over_annual_filings_with_tie_breaks() -> None:
    rows = [
        ("0000000001", "10-K", date(2023, 9, 30), date(2023, 11, 3)),
        ("0000000001", "10-K", date(2024, 9, 28), date(2024, 11, 1)),
        ("0000000001", "10-K", date(2022, 12, 31), date(2023, 2, 1)),
        ("0000000001", "10-K/A", date(2022, 3, 31), date(2023, 1, 1)),
        ("0000000002", "40-F", date(2020, 3, 31), date(2020, 4, 1)),
        ("0000000002", "40-F", date(2021, 6, 30), date(2021, 7, 1)),
        ("0000000003", "20-F", date(2020, 3, 31), date(2020, 4, 1)),
        ("0000000003", "20-F", date(2021, 6, 30), date(2020, 4, 1)),
        ("0000000004", "10-K/A", date(2020, 3, 31), date(2020, 4, 1)),
    ]
    frame = pl.DataFrame(
        rows,
        schema={
            "cik": pl.String,
            "form": pl.String,
            "report_date": pl.Date,
            "filing_date": pl.Date,
        },
        orient="row",
    )

    months = fiscal_year_end_months_from_filings(frame)

    assert months == {"0000000001": 9, "0000000002": 6, "0000000003": 3}
    assert fiscal_year_end_month(months, "0000000004") == 12
    assert fiscal_year_end_months_from_filings(frame.head(0)) == {}


def test_document_date_uses_the_new_york_calendar() -> None:
    assert document_date(datetime(2026, 1, 1, 3, 0, 0, tzinfo=UTC)) == date(2025, 12, 31)
    assert document_date(datetime(2025, 7, 31, 20, 30, 25, tzinfo=UTC)) == date(2025, 7, 31)
    with pytest.raises(ValueError, match="timezone-aware"):
        document_date(datetime(2025, 7, 31, 20, 30, 25))


def test_doc_context_copies_metadata_and_validates_the_fiscal_month() -> None:
    release = PressRelease(
        cik=APPLE_CIK,
        accession=APPLE_Q3_8K,
        document="a8kex991.htm",
        acceptance_ts=APPLE_Q3_ACCEPTANCE,
        ts_imputed=True,
        text=APPLE_Q3_TEXT,
    )
    ctx = doc_context(release, 9)

    assert ctx == DocContext(
        cik=APPLE_CIK,
        accession=APPLE_Q3_8K,
        document="a8kex991.htm",
        acceptance_ts=APPLE_Q3_ACCEPTANCE,
        ts_imputed=True,
        fiscal_year_end_month=9,
        document_date=date(2025, 7, 31),
    )
    for bad_month in (0, 13, True):
        with pytest.raises(ValueError, match="fiscal_year_end_month"):
            doc_context(release, bad_month)


def test_press_releases_from_filings_text_joins_sections_and_filters() -> None:
    frame = pl.DataFrame(
        [
            (
                APPLE_CIK,
                APPLE_Q3_8K,
                APPLE_Q3_ACCEPTANCE,
                False,
                "primary.htm",
                "primary",
                "2.02",
                1,
                "primary text",
            ),
            (
                SHOP_CIK,
                SHOP_8K,
                SHOP_ACCEPTANCE,
                True,
                "shop-ex991.htm",
                "EX-99.1",
                "unsegmented",
                2,
                SHOP_SECOND_SECTION,
            ),
            (
                SHOP_CIK,
                SHOP_8K,
                SHOP_ACCEPTANCE,
                True,
                "shop-ex991.htm",
                "EX-99.1",
                "unsegmented",
                1,
                SHOP_FIRST_SECTION,
            ),
        ],
        schema={
            "cik": pl.String,
            "accession": pl.String,
            "acceptance_ts": pl.Datetime("us", "UTC"),
            "ts_imputed": pl.Boolean,
            "document": pl.String,
            "doc_type": pl.String,
            "section": pl.String,
            "section_order": pl.Int64,
            "text": pl.String,
        },
        orient="row",
    )

    releases = press_releases_from_filings_text(frame)

    assert len(releases) == 1
    release = releases[0]
    assert release.cik == SHOP_CIK
    assert release.accession == SHOP_8K
    assert release.document == "shop-ex991.htm"
    assert release.acceptance_ts == SHOP_ACCEPTANCE
    assert release.ts_imputed is True
    assert release.text == SHOP_FIRST_SECTION + "\n\n" + SHOP_SECOND_SECTION

    with pytest.raises(ValueError, match="missing columns"):
        press_releases_from_filings_text(frame.drop("text"))
    naive = frame.with_columns(
        pl.Series(
            "acceptance_ts",
            [datetime(2025, 7, 31, 20, 30, 25)] * frame.height,
            dtype=pl.Datetime("us"),
        )
    )
    with pytest.raises(ValueError, match="timezone-aware"):
        press_releases_from_filings_text(naive)


def test_press_releases_from_filings_text_returns_empty_for_empty_frames() -> None:
    assert press_releases_from_filings_text(pl.DataFrame()) == []
    contract_columns = [
        "cik",
        "accession",
        "acceptance_ts",
        "ts_imputed",
        "document",
        "doc_type",
        "section",
        "section_order",
        "text",
    ]
    empty = pl.DataFrame(schema={name: pl.String for name in contract_columns})
    assert press_releases_from_filings_text(empty) == []


def test_settings_environment_is_not_needed_for_recorded_replay(
    database: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY", "LLM_EXTRA_HEADERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("edgarpit.guidance.run.Settings", lambda: Settings(_env_file=None))
    data = tmp_path / "cache"
    write_recording(
        data,
        APPLE_CIK,
        APPLE_Q3_8K,
        APPLE_Q3_TEXT,
        json.dumps({"items": [revenue_item(APPLE_Q3_EVIDENCE)]}),
    )

    report = extract_guidance(
        database, data, source="llm", mode="recorded", accessions=[APPLE_Q3_8K]
    )

    assert report.items == 1
    assert report.cached == 1
