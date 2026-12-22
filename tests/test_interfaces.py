"""Frozen-signature checks for the Epic 00 and Phase 2 interfaces.

Every function and dataclass here is a contract other workstreams code
against; ``inspect.signature`` catches any accidental change.
"""

from __future__ import annotations

import dataclasses
import inspect
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from typer.main import get_command
from typer.testing import CliRunner

from edgarpit import concepts, fetch, load, query, ratios, rawcache, sec_client
from edgarpit.cli import app
from edgarpit.config import Settings
from edgarpit.fx import valet
from edgarpit.guidance import (
    cli_eval,
    cli_query,
    evaluate,
    llm_extract,
    normalize,
    regex_extract,
)
from edgarpit.guidance import label as guidance_label
from edgarpit.guidance import run as guidance_run
from edgarpit.ingest import companyfacts, headers, submissions
from edgarpit.llm import provider
from edgarpit.text import clean, discover, ingest, segment

EXPECTED_SIGNATURES = {
    submissions.parse_submissions: (
        "(main: 'Mapping[str, Any]', pages: 'Sequence[Mapping[str, Any]]') -> 'pl.DataFrame'"
    ),
    submissions.explode_8k_items: (
        "(filings: 'pl.DataFrame', item_labels: 'Mapping[str, str]') -> 'pl.DataFrame'"
    ),
    headers.parse_header: "(text: 'str') -> 'HeaderInfo'",
    headers.apply_acceptance: (
        "(filings: 'pl.DataFrame', headers: 'Mapping[str, HeaderInfo]') -> 'pl.DataFrame'"
    ),
    companyfacts.parse_companyfacts: "(doc: 'Mapping[str, Any]') -> 'pl.DataFrame'",
    load.load_tables: (
        "(con: 'duckdb.DuckDBPyConnection', *, filings: 'pl.DataFrame', "
        "events_8k: 'pl.DataFrame', facts_raw: 'pl.DataFrame', "
        "filings_text: 'pl.DataFrame', fx_daily: 'pl.DataFrame', "
        "guidance: 'pl.DataFrame | None' = None) -> 'None'"
    ),
    load.build_from_raw: "(raw_dir: 'Path', out_dir: 'Path') -> 'Path'",
    ratios.compute_ratio: "(numerator: 'RatioInput', denominator: 'RatioInput') -> 'RatioValue'",
    query.asof: (
        "(identifier: 'str', field: 'str', asof_ts: 'datetime | str', "
        "period: \"Literal['FY', 'Q']\" = 'FY', n: 'int' = 1, *, "
        "db: 'str | Path | duckdb.DuckDBPyConnection | None' = None, "
        "currency: \"Literal['USD'] | None\" = None) -> 'list[AsOfResult]'"
    ),
    query.history: (
        "(identifier: 'str', field: 'str', period: \"Literal['FY', 'Q'] | None\" = None, *, "
        "db: 'str | Path | duckdb.DuckDBPyConnection | None' = None, "
        "currency: \"Literal['USD'] | None\" = None) -> 'list[AsOfResult]'"
    ),
    query.events: (
        "(identifier: 'str', item: 'str | None' = None, start: 'datetime | str | None' = None, "
        "end: 'datetime | str | None' = None, *, "
        "db: 'str | Path | duckdb.DuckDBPyConnection | None' = None) -> 'list[EventResult]'"
    ),
    concepts.load_concept_map: "(path: 'Path | None' = None) -> 'ConceptMap'",
    concepts.ConceptMap.lookup: (
        "(self, taxonomy: 'str', concept: 'str') -> 'tuple[str, int] | None'"
    ),
    # Phase 2 (decisions A-30, A-31, A-32, A-34).
    fetch.fetch_universe: (
        "(issuers: 'Sequence[Issuer]', out_dir: 'Path | str', *, client: 'SecClient', "
        "refresh: 'bool' = True, incremental: 'bool' = False) -> 'FetchReport'"
    ),
    fetch.submissions_unchanged: (
        "(cached: 'Mapping[str, Any] | None', fresh: 'Mapping[str, Any]') -> 'bool'"
    ),
    rawcache.document_key: "(accession: 'str', filename: 'str') -> 'str'",
    sec_client.filing_index_url: "(cik: 'str', accession: 'str') -> 'str'",
    sec_client.document_url: "(cik: 'str', accession: 'str', filename: 'str') -> 'str'",
    valet.valet_url: (
        "(series: 'str', start: 'date | None' = None, end: 'date | None' = None) -> 'str'"
    ),
    valet.parse_valet: ("(doc: 'Mapping[str, Any]', series: 'str' = 'FXUSDCAD') -> 'pl.DataFrame'"),
    discover.exhibit_documents: "(index_headers_html: 'str') -> 'list[DocumentRef]'",
    clean.html_to_text: "(html: 'str') -> 'str'",
    segment.segment_items: ("(text: 'str', expected_items: 'Sequence[str]') -> 'list[Section]'"),
    ingest.ingest_text: (
        "(raw: 'RawCache', cik: 'str', accessions: 'Sequence[str]', "
        "filings: 'pl.DataFrame') -> 'pl.DataFrame'"
    ),
    # Phase 3 (decisions A-45 to A-50).
    provider.request_key: (
        "(messages: 'Sequence[Message]', *, accession: 'str', extractor_version: 'str', "
        "temperature: 'float' = 0.0) -> 'str'"
    ),
    provider.LLMProvider.__init__: (
        "(self, settings: 'Settings', *, cache: 'RawCache', mode: 'ProviderMode' = 'recorded', "
        "limiter: 'Any' = None, transport: 'httpx.BaseTransport | None' = None) -> 'None'"
    ),
    provider.LLMProvider.complete: (
        "(self, messages: 'Sequence[Message]', *, cik: 'str', accession: 'str', "
        "extractor_version: 'str', temperature: 'float' = 0.0, max_tokens: 'int' = 1200) "
        "-> 'LLMResponse'"
    ),
    provider.LLMProvider.request_key: (
        "(messages: 'Sequence[Message]', *, accession: 'str', extractor_version: 'str', "
        "temperature: 'float' = 0.0) -> 'str'"
    ),
    normalize.normalize_amount: (
        "(value: 'str', scale: 'str | None', unit_hint: 'str') -> 'tuple[float, str, str | None]'"
    ),
    normalize.parse_period: (
        "(text: 'str', *, fiscal_year_end_month: 'int', document_date: 'date') "
        "-> 'PeriodRef | None'"
    ),
    normalize.normalize_metric: "(label: 'str') -> 'tuple[str, str]'",
    llm_extract.build_messages: "(text: 'str') -> 'list[Message]'",
    llm_extract.parse_response: (
        "(content: 'str', text: 'str', ctx: 'DocContext') -> 'tuple[pl.DataFrame, ExtractStats]'"
    ),
    llm_extract.extract_llm: (
        "(text: 'str', ctx: 'DocContext', provider: 'LLMProvider') "
        "-> 'tuple[pl.DataFrame, ExtractStats]'"
    ),
    regex_extract.extract_regex: "(text: 'str', ctx: 'DocContext') -> 'pl.DataFrame'",
    evaluate.load_gold: "(path: 'Path') -> 'list[GoldDoc]'",
    evaluate.match_items: (
        "(pred: 'Sequence[GoldItem]', gold: 'Sequence[GoldItem]') "
        "-> 'list[tuple[GoldItem | None, GoldItem | None]]'"
    ),
    evaluate.score: (
        "(pred_by_doc: 'Mapping[tuple[str, str], Sequence[GoldItem]]', "
        "gold_docs: 'Sequence[GoldDoc]', *, seed: 'int' = 0, resamples: 'int' = 1000) "
        "-> 'EvalReport'"
    ),
    evaluate.EvalReport.to_json: "(self) -> 'str'",
    evaluate.EvalReport.to_markdown: "(self) -> 'str'",
    guidance_label.run_labeller: ("(sample: 'Path', gold: 'Path', *, docs_dir: 'Path') -> 'None'"),
    guidance_label.check_gold: "(gold: 'Path') -> 'None'",
    guidance_run.extract_guidance: (
        "(db: 'Path', data_dir: 'Path', *, source: \"Literal['llm', 'regex']\", "
        "mode: 'ProviderMode' = 'recorded', since: 'date | None' = None, "
        "limit: 'int | None' = None, accessions: 'Sequence[str] | None' = None) "
        "-> 'ExtractRunReport'"
    ),
    cli_query.run_guidance_query: (
        "(db: 'Path', *, cik: 'str | None', ticker: 'str | None', asof_ts: 'str', "
        "metric: 'str | None' = None, source: \"Literal['llm', 'regex']\" = 'llm', "
        "json_output: 'bool' = False) -> 'None'"
    ),
    cli_eval.run_eval: (
        "(gold: 'Path', docs: 'Path', *, source: \"Literal['llm', 'regex', 'both']\", "
        "split: \"Literal['dev', 'test']\" = 'dev', final: 'bool' = False, "
        "recorded: 'Path | None' = None, out: 'Path | None' = None) -> 'None'"
    ),
}

EXPECTED_DATACLASS_FIELDS = {
    headers.HeaderInfo: ("accession", "form", "acceptance_ts", "filing_date", "period", "items"),
    ratios.RatioInput: ("field", "value", "unit", "currency"),
    ratios.RatioValue: ("value", "unit", "currency", "numerator", "denominator"),
    query.AsOfResult: (
        "cik",
        "ticker",
        "field",
        "value",
        "unit",
        "currency",
        "period_start",
        "period_end",
        "period_type",
        "accession",
        "form",
        "acceptance_ts",
        "version",
        "is_restatement",
        "ts_imputed",
        "restatement_kind",
        "asof_ts",
    ),
    query.EventResult: (
        "cik",
        "ticker",
        "accession",
        "form",
        "acceptance_ts",
        "ts_imputed",
        "item_code",
        "item_label",
    ),
    discover.DocumentRef: ("accession", "filename", "doc_type"),
    segment.Section: ("section", "order", "text"),
    provider.Message: ("role", "content"),
    provider.LLMResponse: ("content", "finish_reason", "prompt_tokens", "completion_tokens"),
    normalize.PeriodRef: ("period_type", "fiscal_year", "fiscal_quarter"),
    llm_extract.DocContext: (
        "cik",
        "accession",
        "document",
        "acceptance_ts",
        "ts_imputed",
        "fiscal_year_end_month",
        "document_date",
    ),
    llm_extract.ExtractStats: ("items", "dropped_no_evidence", "dropped_invalid"),
    evaluate.GoldItem: (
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
    ),
    evaluate.GoldDoc: (
        "accession",
        "document",
        "cik",
        "ticker",
        "split",
        "has_guidance",
        "items",
        "notes",
    ),
    guidance_run.ExtractRunReport: (
        "documents",
        "requests",
        "cached",
        "items",
        "dropped",
        "failures",
    ),
}


def test_function_signatures_are_frozen() -> None:
    for func, expected in EXPECTED_SIGNATURES.items():
        assert str(inspect.signature(func)) == expected, func.__qualname__


def test_dataclass_fields_are_frozen() -> None:
    for cls, expected in EXPECTED_DATACLASS_FIELDS.items():
        assert dataclasses.is_dataclass(cls)
        assert tuple(f.name for f in dataclasses.fields(cls)) == expected, cls.__name__
        assert cls.__dataclass_params__.frozen, cls.__name__


def test_fetch_report_carries_the_incremental_counter() -> None:
    names = tuple(f.name for f in dataclasses.fields(fetch.FetchReport))
    assert names == ("issuers", "elapsed_seconds", "skipped_unchanged")
    assert fetch.FetchReport().skipped_unchanged == 0


def test_valet_client_has_the_sec_client_injection_points() -> None:
    signature = inspect.signature(valet.ValetClient)
    assert list(signature.parameters) == [
        "settings",
        "cache",
        "offline_dir",
        "clock",
        "sleep",
        "transport",
    ]
    assert signature.parameters["cache"].kind is inspect.Parameter.KEYWORD_ONLY


def test_incremental_fetch_accepts_the_keyword(tmp_path: Path) -> None:
    client = sec_client.SecClient(Settings(sec_user_agent="Test User test@example.com"))
    report = fetch.fetch_universe([], tmp_path, client=client, incremental=True)
    assert report.skipped_unchanged == 0
    assert report.requests == 0


def test_currency_is_part_of_the_usd_read_surface() -> None:
    """The USD read replaced the stub; an unsupported currency is still refused."""
    # A currency outside the Literal reaches the runtime guard.
    unsupported: Any = "CAD"
    with pytest.raises(ValueError, match="currency"):
        query.asof("AAPL", "revenue", "2024-01-01T00:00:00Z", currency=unsupported)
    with pytest.raises(ValueError, match="currency"):
        query.history("AAPL", "revenue", currency=unsupported)


# --- Phase 3 interfaces and CLI surface (decisions A-45 to A-50) -------------


def test_phase3_constants_and_exception_hierarchy() -> None:
    assert llm_extract.PROMPT_VERSION == "prompt-v1"
    assert regex_extract.REGEX_VERSION == "regex-v1"
    assert provider.LLMProvider.request_key is provider.request_key
    assert issubclass(provider.MissingRecordingError, provider.LLMProviderError)
    assert provider.LLMProviderError.__bases__ == (Exception,)


PHASE3_COMMANDS = {
    "label": ("--sample", "--gold", "--docs", "--check"),
    "extract-guidance": ("--db", "--data", "--source", "--mode", "--since", "--limit"),
    "eval-guidance": (
        "--gold",
        "--docs",
        "--source",
        "--split",
        "--final",
        "--recorded",
        "--out",
    ),
    "guidance": ("--db", "--cik", "--ticker", "--asof", "--metric", "--source", "--json"),
}


def test_phase3_commands_and_flags_are_registered() -> None:
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0
    commands = get_command(app).commands
    for command, flags in PHASE3_COMMANDS.items():
        assert command in result.stdout
        assert command in commands
        options = {
            option for param in commands[command].params for option in getattr(param, "opts", ())
        }
        assert set(flags) <= options, command
        help_result = CliRunner().invoke(app, [command, "--help"])
        assert help_result.exit_code == 0, help_result.output


def test_label_command_delegates_to_the_labeller(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Path, Path, Path]] = []

    def fake_run_labeller(sample: Path, gold: Path, *, docs_dir: Path) -> None:
        calls.append((sample, gold, docs_dir))

    monkeypatch.setattr(guidance_label, "run_labeller", fake_run_labeller)
    result = CliRunner().invoke(
        app, ["label", "--sample", "sample.csv", "--gold", "gold.jsonl", "--docs", "docs"]
    )
    assert result.exit_code == 0, result.output
    assert calls == [(Path("sample.csv"), Path("gold.jsonl"), Path("docs"))]


def test_label_command_check_delegates_and_needs_sample_without_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checked: list[Path] = []
    monkeypatch.setattr(guidance_label, "check_gold", checked.append)
    result = CliRunner().invoke(app, ["label", "--check", "--gold", "gold.jsonl"])
    assert result.exit_code == 0, result.output
    assert checked == [Path("gold.jsonl")]
    missing = CliRunner().invoke(app, ["label", "--gold", "gold.jsonl"])
    assert missing.exit_code == 2


def test_extract_guidance_command_passes_parsed_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: dict[str, Any] = {}

    def fake_extract(
        db: Path,
        data_dir: Path,
        *,
        source: str,
        mode: str,
        since: date | None,
        limit: int | None,
    ) -> guidance_run.ExtractRunReport:
        received.update(
            db=db, data_dir=data_dir, source=source, mode=mode, since=since, limit=limit
        )
        return guidance_run.ExtractRunReport(
            documents=2, requests=1, cached=1, items=3, dropped=4, failures=0
        )

    monkeypatch.setattr(guidance_run, "extract_guidance", fake_extract)
    result = CliRunner().invoke(
        app,
        [
            "extract-guidance",
            "--db",
            "db.duckdb",
            "--data",
            "data",
            "--source",
            "llm",
            "--mode",
            "record",
            "--since",
            "2024-01-02",
            "--limit",
            "5",
        ],
    )
    assert result.exit_code == 0, result.output
    assert received == {
        "db": Path("db.duckdb"),
        "data_dir": Path("data"),
        "source": "llm",
        "mode": "record",
        "since": date(2024, 1, 2),
        "limit": 5,
    }
    assert "documents: 2" in result.stdout
    assert "failures: 0" in result.stdout


def test_eval_guidance_command_passes_final_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    received: dict[str, Any] = {}

    def fake_run_eval(
        gold: Path,
        docs: Path,
        *,
        source: str,
        split: str,
        final: bool,
        recorded: Path | None,
        out: Path | None,
    ) -> None:
        received.update(
            gold=gold,
            docs=docs,
            source=source,
            split=split,
            final=final,
            recorded=recorded,
            out=out,
        )

    monkeypatch.setattr(cli_eval, "run_eval", fake_run_eval)
    result = CliRunner().invoke(
        app,
        [
            "eval-guidance",
            "--gold",
            "gold.jsonl",
            "--docs",
            "docs",
            "--source",
            "both",
            "--split",
            "test",
            "--final",
            "--recorded",
            "recorded",
            "--out",
            "reports",
        ],
    )
    assert result.exit_code == 0, result.output
    assert received == {
        "gold": Path("gold.jsonl"),
        "docs": Path("docs"),
        "source": "both",
        "split": "test",
        "final": True,
        "recorded": Path("recorded"),
        "out": Path("reports"),
    }


def test_guidance_command_delegates_and_needs_one_identifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: dict[str, Any] = {}

    def fake_query(
        db: Path,
        *,
        cik: str | None,
        ticker: str | None,
        asof_ts: str,
        metric: str | None,
        source: str,
        json_output: bool,
    ) -> None:
        received.update(
            db=db,
            cik=cik,
            ticker=ticker,
            asof_ts=asof_ts,
            metric=metric,
            source=source,
            json_output=json_output,
        )

    monkeypatch.setattr(cli_query, "run_guidance_query", fake_query)
    result = CliRunner().invoke(
        app,
        [
            "guidance",
            "--db",
            "db.duckdb",
            "--ticker",
            "RY",
            "--asof",
            "2024-01-15T00:00:00Z",
            "--metric",
            "revenue",
            "--source",
            "regex",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert received == {
        "db": Path("db.duckdb"),
        "cik": None,
        "ticker": "RY",
        "asof_ts": "2024-01-15T00:00:00Z",
        "metric": "revenue",
        "source": "regex",
        "json_output": True,
    }
    base = ["guidance", "--db", "db.duckdb", "--asof", "2024-01-15T00:00:00Z"]
    assert CliRunner().invoke(app, base).exit_code == 2
    assert CliRunner().invoke(app, [*base, "--cik", "0001000275", "--ticker", "RY"]).exit_code == 2
