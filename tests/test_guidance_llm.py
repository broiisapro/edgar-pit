"""Tests for the LLM guidance extractor, prompt and evidence guard (decision A-47)."""

from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from edgarpit.config import Settings
from edgarpit.guidance import llm_extract
from edgarpit.guidance.llm_extract import (
    MAX_OUTPUT_TOKENS,
    PROMPT_VERSION,
    PROMPTS_DIR,
    TEXT_CHAR_BUDGET,
    DocContext,
    ExtractStats,
    build_messages,
    extract_llm,
    parse_response,
)
from edgarpit.llm.provider import LLMProvider, LLMResponse, Message
from edgarpit.rawcache import RawCache
from edgarpit.schemas import GUIDANCE_COLUMNS, GuidanceSchema

CIK = "0000320193"
ACCESSION = "0000320193-25-000080"
DOCUMENT = "a8kexhibit991.htm"
ACCEPTANCE = datetime(2025, 10, 30, 20, 5, tzinfo=UTC)
DOCUMENT_DATE = date(2025, 10, 30)
FISCAL_Q_SENTENCE = (
    "The Company expects total revenue between $105 billion and $110 billion "
    "for the first quarter of fiscal 2026."
)
MARGIN_SENTENCE = "We anticipate gross margin of approximately 46.5% for the first quarter."
EPS_SENTENCE = "We expect fiscal 2026 adjusted earnings per share of at least $14.25."
DOCUMENT_TEXT = (
    "Northwind Supplies today announced its results for the first quarter of fiscal 2026.\n"
    f"{FISCAL_Q_SENTENCE}\n"
    f"{MARGIN_SENTENCE}\n"
    f"{EPS_SENTENCE}\n"
)


def context(**overrides: Any) -> DocContext:
    values: dict[str, Any] = {
        "cik": CIK,
        "accession": ACCESSION,
        "document": DOCUMENT,
        "acceptance_ts": ACCEPTANCE,
        "ts_imputed": False,
        "fiscal_year_end_month": 9,
        "document_date": DOCUMENT_DATE,
    }
    values.update(overrides)
    return DocContext(**values)


def base_item(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "metric": "revenue",
        "metric_text": "total revenue",
        "basis": "gaap",
        "period": "the first quarter of fiscal 2026",
        "low": "$105 billion",
        "high": "$110 billion",
        "qualifier": "range",
        "unit": "USD",
        "evidence": FISCAL_Q_SENTENCE,
    }
    item.update(overrides)
    return item


def payload(items: list[object] | None = None) -> str:
    return json.dumps({"items": [base_item()] if items is None else items})


def test_prompt_template_has_schema_and_worked_examples() -> None:
    template_path = PROMPTS_DIR / f"{PROMPT_VERSION}.md"
    assert template_path.is_file()
    text = template_path.read_text(encoding="utf-8")
    assert PROMPT_VERSION == "prompt-v4"
    for key in (
        "metric",
        "metric_text",
        "basis",
        "period",
        "low",
        "high",
        "qualifier",
        "unit",
        "evidence",
        "items",
        "revenue",
        "eps_adjusted",
        "gross_margin",
        "percent",
        "USD/shares",
        "at_least",
    ):
        assert key in text
    assert template_path.read_text(encoding="utf-8").count("Example ") >= 3


def test_output_token_cap_covers_long_guidance_tables() -> None:
    """Five 39k-61k character releases hit finish_reason length at 32768 output tokens."""
    assert MAX_OUTPUT_TOKENS >= 65536


def test_build_messages_has_system_and_user_messages_with_guidance_first() -> None:
    text = (
        "Northwind Supplies today reported its quarterly results.\n"
        "This paragraph contains ordinary discussion without a forecast.\n"
        "The Company expects revenue of $5.0 billion to $5.5 billion for fiscal 2027.\n"
        "Analysts discussed gross margin of 41% for the quarter."
    )
    messages = build_messages(text)

    assert [message.role for message in messages] == ["system", "user"]
    assert "items" in messages[0].content
    assert len(messages[0].content) > 0
    user = messages[1].content
    guidance_sentence = (
        "The Company expects revenue of $5.0 billion to $5.5 billion for fiscal 2027."
    )
    ordinary = "This paragraph contains ordinary discussion without a forecast."
    assert guidance_sentence in user and ordinary in user
    assert user.index(guidance_sentence) < user.index(ordinary)
    assert user.startswith(guidance_sentence)
    assert len(user) <= TEXT_CHAR_BUDGET


def test_build_messages_caps_the_user_text_at_the_character_budget() -> None:
    guidance = "The Company expects revenue of $5.0 billion for fiscal 2027."
    filler = " ".join(["Ordinary discussion about operations and products."] * 500)
    text = f"{filler}\n{guidance}\n{'More ordinary filler text. ' * 500}"
    messages = build_messages(text)

    user = messages[1].content
    assert len(user) <= TEXT_CHAR_BUDGET
    assert guidance in user
    assert user.index(guidance) == 0 or user.startswith(guidance)
    assert len(build_messages("")[1].content) == 0


def test_parse_response_valid_item_normalises_and_copies_metadata() -> None:
    frame, stats = parse_response(payload(), DOCUMENT_TEXT, context())

    assert stats == ExtractStats(items=1, dropped_no_evidence=0, dropped_invalid=0)
    assert frame.columns == GUIDANCE_COLUMNS
    assert frame.height == 1
    GuidanceSchema.validate(frame)
    row = frame.row(0, named=True)
    assert row["cik"] == CIK
    assert row["accession"] == ACCESSION
    assert row["document"] == DOCUMENT
    assert row["acceptance_ts"] == ACCEPTANCE
    assert row["ts_imputed"] is False
    assert row["source"] == "llm"
    assert row["extractor_version"] == PROMPT_VERSION
    assert row["item_no"] == 1
    assert row["metric"] == "revenue"
    assert row["metric_text"] == "total revenue"
    assert row["basis"] == "gaap"
    assert row["period_type"] == "Q"
    assert row["fiscal_year"] == 2026
    assert row["fiscal_quarter"] == 1
    assert row["low"] == pytest.approx(105_000_000_000.0)
    assert row["high"] == pytest.approx(110_000_000_000.0)
    assert row["qualifier"] == "range"
    assert row["unit"] == "USD"
    assert row["currency"] == "USD"
    assert row["evidence"] == FISCAL_Q_SENTENCE


def test_parse_response_accepts_a_fenced_json_block() -> None:
    fenced = f"Here is the result:\n```json\n{payload()}\n```\n"
    frame, stats = parse_response(fenced, DOCUMENT_TEXT, context())

    assert stats.items == 1
    assert stats.dropped_invalid == 0
    assert stats.dropped_no_evidence == 0
    assert frame.row(0, named=True)["metric"] == "revenue"


def test_parse_response_drops_hallucinated_evidence() -> None:
    fabricated = base_item(evidence="We expect revenue between $200 billion and $300 billion.")
    frame, stats = parse_response(payload([fabricated]), DOCUMENT_TEXT, context())

    assert stats == ExtractStats(items=0, dropped_no_evidence=1, dropped_invalid=0)
    assert frame.height == 0
    assert frame.columns == GUIDANCE_COLUMNS
    GuidanceSchema.validate(frame)


def test_parse_response_evidence_guard_ignores_whitespace_differences() -> None:
    text = (
        "Northwind today reported results. The Company expects total revenue between "
        "$105 billion\nand $110 billion for the first quarter of fiscal 2026."
    )
    evidence = (
        "The Company expects total revenue between $105 billion and $110 billion "
        "for the first quarter of fiscal 2026."
    )
    frame, stats = parse_response(payload([base_item(evidence=evidence)]), text, context())

    assert stats.items == 1
    assert stats.dropped_no_evidence == 0
    stored = frame.row(0, named=True)["evidence"]
    assert stored in text
    assert stored == evidence.replace(" ", "\n", 1) or " ".join(stored.split()) == evidence


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("metric", "not_a_metric"),
        ("basis", "cash"),
        ("qualifier", "roughly"),
        ("period", "the second half"),
        ("unit", "EUR"),
        ("low", "$115 billion"),
        ("evidence", ""),
    ],
)
def test_parse_response_drops_schema_invalid_items(field: str, bad_value: object) -> None:
    item = base_item(**{field: bad_value})
    frame, stats = parse_response(payload([item]), DOCUMENT_TEXT, context())

    assert stats == ExtractStats(items=0, dropped_no_evidence=0, dropped_invalid=1)
    assert frame.height == 0
    GuidanceSchema.validate(frame)


@pytest.mark.parametrize(
    ("low", "high", "unit", "expected_low", "expected_high", "expected_unit"),
    [
        ("1.2 billion", "1.5bn", "USD", 1_200_000_000.0, 1_500_000_000.0, "USD"),
        ("$1,250 million", "$1.5 B", "USD", 1_250_000_000.0, 1_500_000_000.0, "USD"),
        ("500 thousand", "750k", "USD", 500_000.0, 750_000.0, "USD"),
        ("1.2 mm", "1.4 mm", "CAD", 1_200_000.0, 1_400_000.0, "CAD"),
    ],
)
def test_parse_response_normalises_scale_words_and_currencies(
    low: str,
    high: str,
    unit: str,
    expected_low: float,
    expected_high: float,
    expected_unit: str,
) -> None:
    text = "We project revenue of $1.2 billion to $1.5 billion for fiscal 2027."
    sentence = text
    item = base_item(
        low=low,
        high=high,
        unit=unit,
        period="fiscal 2027",
        qualifier="range",
        evidence=sentence,
    )
    frame, stats = parse_response(payload([item]), text, context())

    assert stats.items == 1, stats
    row = frame.row(0, named=True)
    assert row["low"] == pytest.approx(expected_low)
    assert row["high"] == pytest.approx(expected_high)
    assert row["unit"] == expected_unit
    assert row["currency"] == expected_unit
    assert row["period_type"] == "FY"
    assert row["fiscal_year"] == 2027
    assert row["fiscal_quarter"] is None


def test_parse_response_open_ended_at_least_leaves_high_null() -> None:
    item = base_item(
        metric="eps_adjusted",
        metric_text="adjusted earnings per share",
        basis="non_gaap",
        period="fiscal 2026",
        low="$14.25",
        high=None,
        qualifier="at_least",
        unit="USD/shares",
        evidence=EPS_SENTENCE,
    )
    frame, stats = parse_response(payload([item]), DOCUMENT_TEXT, context())

    assert stats.items == 1, stats
    row = frame.row(0, named=True)
    assert row["metric"] == "eps_adjusted"
    assert row["basis"] == "non_gaap"
    assert row["period_type"] == "FY"
    assert row["fiscal_year"] == 2026
    assert row["fiscal_quarter"] is None
    assert row["low"] == pytest.approx(14.25)
    assert row["high"] is None
    assert row["qualifier"] == "at_least"
    assert row["unit"] == "USD/shares"
    assert row["currency"] == "USD"
    GuidanceSchema.validate(frame)


def test_parse_response_open_ended_at_most_leaves_low_null() -> None:
    text = "We expect revenue of at most $2.0 billion for fiscal 2027."
    item = base_item(
        low=None,
        high="$2.0 billion",
        qualifier="at_most",
        period="fiscal 2027",
        evidence=text,
    )
    frame, stats = parse_response(payload([item]), text, context())

    assert stats.items == 1, stats
    row = frame.row(0, named=True)
    assert row["low"] is None
    assert row["high"] == pytest.approx(2_000_000_000.0)
    assert row["qualifier"] == "at_most"


def test_parse_response_eps_per_share_and_margins_in_percent() -> None:
    eps_item = base_item(
        metric="eps_diluted",
        metric_text="diluted EPS",
        basis="gaap",
        period="the fourth quarter",
        low="$2.10",
        high="$2.10",
        qualifier="point",
        unit="USD/shares",
        evidence="Diluted EPS is expected to be $2.10 for the fourth quarter.",
    )
    margin_item = base_item(
        metric="gross_margin",
        metric_text="gross margin",
        basis="gaap",
        period="the first quarter",
        low="46.5%",
        high="46.5%",
        qualifier="approximately",
        unit="percent",
        evidence=MARGIN_SENTENCE,
    )
    text = f"Diluted EPS is expected to be $2.10 for the fourth quarter.\n{MARGIN_SENTENCE}\n"
    frame, stats = parse_response(payload([eps_item, margin_item]), text, context())

    assert stats.items == 2, stats
    eps_row, margin_row = frame.iter_rows(named=True)
    assert eps_row["metric"] == "eps_diluted"
    assert eps_row["low"] == pytest.approx(2.10)
    assert eps_row["high"] == pytest.approx(2.10)
    assert eps_row["unit"] == "USD/shares"
    assert eps_row["currency"] == "USD"
    assert eps_row["qualifier"] == "point"
    assert eps_row["period_type"] == "Q"
    assert eps_row["fiscal_year"] == 2026
    assert eps_row["fiscal_quarter"] == 4
    assert margin_row["metric"] == "gross_margin"
    assert margin_row["low"] == pytest.approx(46.5)
    assert margin_row["high"] == pytest.approx(46.5)
    assert margin_row["unit"] == "percent"
    assert margin_row["currency"] is None
    assert margin_row["qualifier"] == "approximately"
    assert margin_row["period_type"] == "Q"
    assert margin_row["fiscal_quarter"] == 1


def test_parse_response_quarter_versus_full_year_periods() -> None:
    text = (
        "We expect revenue of $5 billion for fiscal 2027 and revenue of $2 billion "
        "for Q1 fiscal 2027."
    )
    fy_item = base_item(
        low="$5 billion",
        high="$5 billion",
        qualifier="point",
        period="fiscal 2027",
        evidence=text,
    )
    q_item = base_item(
        low="$2 billion",
        high="$2 billion",
        qualifier="point",
        period="Q1 fiscal 2027",
        evidence=text,
    )
    frame, stats = parse_response(payload([fy_item, q_item]), text, context())

    assert stats.items == 2, stats
    rows = frame.iter_rows(named=True)
    first, second = next(rows), next(rows)
    assert (first["period_type"], first["fiscal_year"], first["fiscal_quarter"]) == (
        "FY",
        2027,
        None,
    )
    assert (second["period_type"], second["fiscal_year"], second["fiscal_quarter"]) == (
        "Q",
        2027,
        1,
    )


@pytest.mark.parametrize(
    ("wording", "fiscal_year_end_month", "expected"),
    [
        ("2024", 9, ("FY", 2024, None)),
        ("1Q24", 9, ("Q", 2024, 1)),
        ("Q1'24", 9, ("Q", 2024, 1)),
        ("Q1\u201924", 9, ("Q", 2024, 1)),
        ("June 2017 quarter", 6, ("Q", 2017, 4)),
        ("Three Months Ending January 31, 2022", 7, ("Q", 2022, 2)),
        ("fiscal year ending June 30, 2019", 6, ("FY", 2019, None)),
        ("first quarter of the fiscal year ending June 30, 2019", 6, ("Q", 2019, 1)),
        ("quarter ending July 1, 2023", 6, ("Q", 2023, 4)),
        ("fiscal year ended January 1, 2022", 12, ("FY", 2021, None)),
        ("2019 operating plan", 12, ("FY", 2019, None)),
        ("fiscal 2027", 9, ("FY", 2027, None)),
        ("Q1 fiscal 2027", 9, ("Q", 2027, 1)),
        ("the fourth quarter", 9, ("Q", 2026, 4)),
    ],
)
def test_parse_response_normalises_common_period_wording(
    wording: str,
    fiscal_year_end_month: int,
    expected: tuple[str, int, int | None],
) -> None:
    item = base_item(period=wording)
    frame, stats = parse_response(
        payload([item]),
        DOCUMENT_TEXT,
        context(fiscal_year_end_month=fiscal_year_end_month),
    )

    assert stats.items == 1, stats
    row = frame.row(0, named=True)
    assert (row["period_type"], row["fiscal_year"], row["fiscal_quarter"]) == expected


@pytest.mark.parametrize(
    "wording",
    [
        "2022 & 2023",
        "second half of the fiscal year ending June 30, 2019",
        "three quarters ending September 2025",
        "quarter ending August 2025",
    ],
)
def test_parse_response_rejects_a_period_that_is_not_one_fiscal_quarter_or_year(
    wording: str,
) -> None:
    frame, stats = parse_response(
        payload([base_item(period=wording)]),
        DOCUMENT_TEXT,
        context(),
    )

    assert stats == ExtractStats(items=0, dropped_no_evidence=0, dropped_invalid=1)
    assert frame.height == 0


def test_parse_response_keeps_negative_decline_range_in_order() -> None:
    text = "Guidance assumes an organic sales decline in the range of 13% to 9%."
    item = base_item(
        metric="revenue",
        metric_text="organic sales",
        basis="non_gaap",
        period="fiscal 2021",
        low="-13%",
        high="-9%",
        qualifier="range",
        unit="percent",
        evidence=text,
    )
    frame, stats = parse_response(payload([item]), text, context())

    assert stats.items == 1, stats
    row = frame.row(0, named=True)
    assert row["low"] == -13.0
    assert row["high"] == -9.0
    assert row["unit"] == "percent"
    assert row["currency"] is None


def test_parse_response_reads_a_bare_dollar_sign_in_the_stated_canadian_unit() -> None:
    item = base_item(low="$20.2 billion", high="$20.8 billion", unit="CAD")
    frame, stats = parse_response(payload([item]), DOCUMENT_TEXT, context())

    assert stats.items == 1, stats
    row = frame.row(0, named=True)
    assert (row["low"], row["high"]) == (20_200_000_000.0, 20_800_000_000.0)
    assert (row["unit"], row["currency"]) == ("CAD", "CAD")


def test_parse_response_rejects_us_dollars_with_a_canadian_unit() -> None:
    item = base_item(low="US$20.2 billion", high="US$20.8 billion", unit="CAD")
    _frame, stats = parse_response(payload([item]), DOCUMENT_TEXT, context())

    assert stats == ExtractStats(items=0, dropped_no_evidence=0, dropped_invalid=1)


def test_parse_response_accepts_structured_period_fields() -> None:
    item = base_item(period=None, period_type="Q", fiscal_year=2026, fiscal_quarter=2)
    frame, stats = parse_response(payload([item]), DOCUMENT_TEXT, context())

    assert stats.items == 1, stats
    row = frame.row(0, named=True)
    assert (row["period_type"], row["fiscal_year"], row["fiscal_quarter"]) == ("Q", 2026, 2)


def test_parse_response_counts_and_orders_kept_and_dropped_items() -> None:
    valid_two = base_item(
        metric="gross_margin",
        metric_text="gross margin",
        basis="gaap",
        period="the first quarter",
        low="46.5%",
        high="46.5%",
        qualifier="approximately",
        unit="percent",
        evidence=MARGIN_SENTENCE,
    )
    invalid = base_item(metric="not_a_metric")
    hallucinated = base_item(evidence="A sentence that is not in the document.")
    frame, stats = parse_response(
        payload([valid_two, invalid, base_item(), hallucinated]),
        DOCUMENT_TEXT,
        context(),
    )

    assert stats == ExtractStats(items=2, dropped_no_evidence=1, dropped_invalid=1)
    assert frame["item_no"].to_list() == [1, 2]
    assert frame["metric"].to_list() == ["gross_margin", "revenue"]
    assert frame["evidence"].to_list() == [MARGIN_SENTENCE, FISCAL_Q_SENTENCE]
    GuidanceSchema.validate(frame)


def test_parse_response_rejects_non_json_and_bad_top_level_shapes() -> None:
    with pytest.raises(ValueError, match="not valid JSON"):
        parse_response("not json", DOCUMENT_TEXT, context())
    with pytest.raises(ValueError, match="items list"):
        parse_response('{"guidance": []}', DOCUMENT_TEXT, context())
    with pytest.raises(ValueError, match="items"):
        parse_response('"just a string"', DOCUMENT_TEXT, context())


@given(
    text=st.text(min_size=5, max_size=300),
    start=st.integers(min_value=0, max_value=1000),
    length=st.integers(min_value=1, max_value=80),
)
def test_property_every_kept_evidence_is_a_substring_of_the_text(
    text: str, start: int, length: int
) -> None:
    position = start % len(text)
    evidence = text[position : position + length]
    item = base_item(evidence=evidence)
    frame, stats = parse_response(payload([item]), text, context())

    assert stats.items == frame.height
    for kept_evidence in frame["evidence"].to_list():
        assert kept_evidence in text
        assert 1 <= len(kept_evidence) <= 500


class RecordingProvider:
    """Provider stub that returns one fixed response and records calls."""

    def __init__(self, content: str) -> None:
        self.content = content
        self.calls: list[dict[str, Any]] = []

    def complete(
        self,
        messages: list[Message],
        *,
        cik: str,
        accession: str,
        extractor_version: str,
        temperature: float = 0.0,
        max_tokens: int = 1200,
    ) -> LLMResponse:
        self.calls.append(
            {
                "messages": messages,
                "cik": cik,
                "accession": accession,
                "extractor_version": extractor_version,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
        )
        return LLMResponse(
            content=self.content, finish_reason="stop", prompt_tokens=3, completion_tokens=4
        )


def test_extract_llm_makes_one_provider_call_per_document() -> None:
    provider = RecordingProvider(payload())
    frame, stats = extract_llm(DOCUMENT_TEXT, context(), cast(LLMProvider, provider))

    assert len(provider.calls) == 1
    call = provider.calls[0]
    assert call["messages"] == build_messages(DOCUMENT_TEXT)
    assert call["cik"] == CIK
    assert call["accession"] == ACCESSION
    assert call["extractor_version"] == PROMPT_VERSION
    assert call["temperature"] == 0.0
    assert call["max_tokens"] == llm_extract.MAX_OUTPUT_TOKENS
    assert stats.items == 1
    assert frame.row(0, named=True)["metric"] == "revenue"


def test_extract_llm_replays_a_recorded_provider_response(tmp_path: Path) -> None:
    cache = RawCache(tmp_path)
    messages = build_messages(DOCUMENT_TEXT)
    key = LLMProvider.request_key(
        messages,
        accession=ACCESSION,
        extractor_version=PROMPT_VERSION,
    )
    stored_response = {
        "content": payload(),
        "finish_reason": "stop",
        "prompt_tokens": 10,
        "completion_tokens": 20,
    }
    cache.write(
        "llm",
        CIK,
        key,
        json.dumps(stored_response).encode("utf-8"),
        url="https://llm.example/v1/chat/completions",
        http_status=200,
    )
    provider = LLMProvider(Settings(_env_file=None), cache=cache, mode="recorded")

    frame, stats = extract_llm(DOCUMENT_TEXT, context(), provider)

    assert stats == ExtractStats(items=1, dropped_no_evidence=0, dropped_invalid=0)
    assert frame.row(0, named=True)["metric"] == "revenue"
    assert frame.row(0, named=True)["extractor_version"] == PROMPT_VERSION


def test_extract_llm_propagates_provider_errors() -> None:
    class FailingProvider:
        def complete(self, *args: object, **kwargs: object) -> LLMResponse:
            raise RuntimeError("provider failed")

    with pytest.raises(RuntimeError, match="provider failed"):
        extract_llm(DOCUMENT_TEXT, context(), cast(LLMProvider, FailingProvider()))


# --- tools/record_guidance.py ------------------------------------------------


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Import ``tools/record_guidance.py`` by path, without its request spacing."""
    path = Path(__file__).resolve().parents[1] / "tools" / "record_guidance.py"
    spec = importlib.util.spec_from_file_location("record_guidance", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "REQUEST_SPACING_SECONDS", 0.0)
    return module


def live_settings() -> Settings:
    return Settings(
        _env_file=None,
        llm_base_url="https://endpoint.invalid/v1",
        llm_model="vendor/configured-model",
        llm_api_key="secret-key",
    )


def completion(content: str, finish_reason: str = "stop") -> httpx.Response:
    choice = {"message": {"content": content}, "finish_reason": finish_reason}
    usage = {"prompt_tokens": 7, "completion_tokens": 3}
    return httpx.Response(200, json={"choices": [choice], "usage": usage})


def run_recorder(
    recorder: ModuleType, root: Path, respond: Callable[[int], httpx.Response], **options: Any
) -> tuple[Any, int]:
    """Record three documents; ``respond`` maps the request number to a response."""
    documents = [
        recorder.Document(text=DOCUMENT_TEXT, ctx=context(accession=f"0000320193-25-00008{number}"))
        for number in range(3)
    ]
    sent = 0

    def handle(_request: httpx.Request) -> httpx.Response:
        nonlocal sent
        sent += 1
        return respond(sent)

    summary = recorder.record(
        documents, root, live_settings(), transport=httpx.MockTransport(handle), **options
    )
    return summary, sent


def test_recorder_rerun_only_requests_what_is_missing(recorder: ModuleType, tmp_path: Path) -> None:
    first, sent = run_recorder(recorder, tmp_path, lambda _n: completion(payload()), limit=2)
    assert (sent, first.recorded, first.missing) == (2, 2, 1)
    assert (first.prompt_tokens, first.completion_tokens) == (14, 6)

    second, sent = run_recorder(recorder, tmp_path, lambda _n: completion(payload()))
    assert (sent, second.already_stored, second.recorded, second.missing) == (1, 2, 1, 0)

    third, sent = run_recorder(recorder, tmp_path, lambda _n: completion(payload()))
    assert (sent, third.requests, third.already_stored) == (0, 0, 3)
    assert RawCache(tmp_path).verify().ok


def test_recorder_stops_at_the_first_refusal_and_resumes(
    recorder: ModuleType, tmp_path: Path
) -> None:
    summary, sent = run_recorder(
        recorder,
        tmp_path,
        lambda number: completion(payload()) if number == 1 else httpx.Response(429),
    )
    assert (sent, summary.recorded, summary.missing, summary.refused) == (2, 1, 2, True)

    resumed, sent = run_recorder(recorder, tmp_path, lambda _n: completion(payload()))
    assert (sent, resumed.already_stored, resumed.missing) == (2, 1, 0)


@pytest.mark.parametrize(
    "bad",
    [
        completion(payload(), finish_reason="length"),
        completion("not JSON"),
        completion(payload([base_item(metric_text="Configured-Model revenue")])),
    ],
    ids=["truncated", "malformed", "names-the-model"],
)
def test_recorder_never_stores_an_unusable_response(
    recorder: ModuleType, tmp_path: Path, bad: httpx.Response
) -> None:
    summary, _sent = run_recorder(
        recorder, tmp_path, lambda number: bad if number == 1 else completion(payload())
    )
    assert (summary.recorded, len(summary.failed), summary.missing) == (2, 1, 1)

    _resumed, sent = run_recorder(recorder, tmp_path, lambda _n: completion(payload()))
    assert sent == 1


def test_recorder_does_not_retry_a_timed_out_request(recorder: ModuleType, tmp_path: Path) -> None:
    def respond(_number: int) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    summary, sent = run_recorder(recorder, tmp_path, respond)
    assert (sent, summary.recorded, len(summary.failed)) == (3, 0, 3)


def test_recorder_commits_no_endpoint_detail(recorder: ModuleType, tmp_path: Path) -> None:
    run_recorder(recorder, tmp_path, lambda _n: completion(payload()))
    stored = "".join(p.read_text() for p in tmp_path.rglob("*") if p.is_file())
    assert "endpoint.invalid" not in stored
    assert "configured-model" not in stored
    assert "secret-key" not in stored


def test_committed_reference_recordings_are_complete_and_verified() -> None:
    root = Path(__file__).parent / "fixtures" / "guidance"
    cache = RawCache(root)
    report = cache.verify()
    assert report.ok, (report.missing[:5], report.mismatched[:5], report.unlisted[:5])
    for row in cache.manifest_rows():
        assert (row["endpoint"], row["url"]) == (
            "llm",
            "https://llm.example/v1/chat/completions",
        )
        body = json.loads((root / row["path"]).read_text(encoding="utf-8"))
        assert set(body) == {"content", "finish_reason", "prompt_tokens", "completion_tokens"}
        assert body["finish_reason"] == "stop", row["path"]


def test_recorder_reads_json_headers_from_the_settings_file(
    recorder: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / "settings.env"
    env_file.write_text('LLM_EXTRA_HEADERS={"X-Session": "one"}\n', encoding="utf-8")
    monkeypatch.delenv("LLM_EXTRA_HEADERS", raising=False)
    seen: list[Settings] = []

    def fake_record(
        _documents: object, _root: Path, settings: Settings, **_options: object
    ) -> object:
        seen.append(settings)
        return recorder.RunSummary()

    monkeypatch.setattr(recorder, "record", fake_record)
    assert recorder.main(["--set", "reference", "--env-file", str(env_file)]) == 0
    assert seen[0].llm_extra_headers == {"X-Session": "one"}
