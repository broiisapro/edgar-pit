"""Tests for the deterministic regex guidance baseline (decision A-47)."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from edgarpit.guidance.llm_extract import DocContext
from edgarpit.guidance.regex_extract import REGEX_VERSION, extract_regex
from edgarpit.schemas import GUIDANCE_COLUMNS, GuidanceSchema


def make_ctx(
    *,
    fiscal_year_end_month: int = 9,
    document_date: date = date(2025, 10, 30),
    ts_imputed: bool = False,
) -> DocContext:
    return DocContext(
        cik="0000320193",
        accession="0000320193-25-000080",
        document="a8kexhibit991.htm",
        acceptance_ts=datetime(2025, 10, 30, 20, 5, tzinfo=UTC),
        ts_imputed=ts_imputed,
        fiscal_year_end_month=fiscal_year_end_month,
        document_date=document_date,
    )


PROSE_CASES = [
    (
        "The Company expects total revenue to be between $105 billion and $110 billion "
        "for the first quarter of fiscal 2026.",
        "revenue",
        "total revenue",
        "gaap",
        ("Q", 2026, 1),
        (105_000_000_000.0, 110_000_000_000.0),
        "range",
        "USD",
        "USD",
    ),
    (
        "We anticipate revenue in the range of $105 to $110 billion for fiscal 2026.",
        "revenue",
        "revenue",
        "gaap",
        ("FY", 2026, None),
        (105_000_000_000.0, 110_000_000_000.0),
        "range",
        "USD",
        "USD",
    ),
    (
        "The company projects capital expenditures of approximately $1.2 billion for fiscal 2026.",
        "capex",
        "capital expenditures",
        "gaap",
        ("FY", 2026, None),
        (1_200_000_000.0, 1_200_000_000.0),
        "approximately",
        "USD",
        "USD",
    ),
    (
        "Management forecasts free cash flow of at least $800 million for fiscal 2026.",
        "free_cash_flow",
        "free cash flow",
        "non_gaap",
        ("FY", 2026, None),
        (800_000_000.0, None),
        "at_least",
        "USD",
        "USD",
    ),
    (
        "The company guides adjusted EBITDA of up to $2.0 billion for fiscal 2026.",
        "ebitda_adjusted",
        "adjusted EBITDA",
        "non_gaap",
        ("FY", 2026, None),
        (None, 2_000_000_000.0),
        "at_most",
        "USD",
        "USD",
    ),
    (
        "The company sees gross margin of 46.0% to 47.0% for the first quarter of fiscal 2026.",
        "gross_margin",
        "gross margin",
        "gaap",
        ("Q", 2026, 1),
        (46.0, 47.0),
        "range",
        "percent",
        None,
    ),
    (
        "We expect operating income of $5 billion to $6 billion for fiscal 2026.",
        "operating_income",
        "operating income",
        "gaap",
        ("FY", 2026, None),
        (5_000_000_000.0, 6_000_000_000.0),
        "range",
        "USD",
        "USD",
    ),
    (
        "We expect net income of $1,250 million for fiscal 2026.",
        "net_income",
        "net income",
        "gaap",
        ("FY", 2026, None),
        (1_250_000_000.0, 1_250_000_000.0),
        "point",
        "USD",
        "USD",
    ),
    (
        "We expect fiscal 2026 adjusted earnings per share of C$14.25.",
        "eps_adjusted",
        "adjusted earnings per share",
        "non_gaap",
        ("FY", 2026, None),
        (14.25, 14.25),
        "point",
        "CAD/shares",
        "CAD",
    ),
    (
        "The company expects GAAP diluted EPS of $9.25 to $9.65 for fiscal 2026.",
        "eps_diluted",
        "GAAP diluted EPS",
        "gaap",
        ("FY", 2026, None),
        (9.25, 9.65),
        "range",
        "USD/shares",
        "USD",
    ),
    (
        "The Company expects first quarter total revenue between $105 billion and $110 billion.",
        "revenue",
        "total revenue",
        "gaap",
        ("Q", 2026, 1),
        (105_000_000_000.0, 110_000_000_000.0),
        "range",
        "USD",
        "USD",
    ),
    (
        "Total revenue guidance of $105 billion to $110 billion for fiscal 2026.",
        "revenue",
        "Total revenue",
        "gaap",
        ("FY", 2026, None),
        (105_000_000_000.0, 110_000_000_000.0),
        "range",
        "USD",
        "USD",
    ),
    (
        "Adjusted EPS guidance of approximately $9.25 for fiscal 2026.",
        "eps_adjusted",
        "Adjusted EPS",
        "non_gaap",
        ("FY", 2026, None),
        (9.25, 9.25),
        "approximately",
        "USD/shares",
        "USD",
    ),
    (
        "Operating income guidance between $5 billion and $6 billion for fiscal 2026.",
        "operating_income",
        "Operating income",
        "gaap",
        ("FY", 2026, None),
        (5_000_000_000.0, 6_000_000_000.0),
        "range",
        "USD",
        "USD",
    ),
    (
        "Revenue is expected to grow 10% to 12% for fiscal 2026.",
        "revenue",
        "Revenue",
        "gaap",
        ("FY", 2026, None),
        (10.0, 12.0),
        "range",
        "percent",
        None,
    ),
    (
        "Adjusted EPS is expected to grow approximately 15% for fiscal 2026.",
        "eps_adjusted",
        "Adjusted EPS",
        "non_gaap",
        ("FY", 2026, None),
        (15.0, 15.0),
        "approximately",
        "percent",
        None,
    ),
    (
        "Total revenue is expected to be between $105 billion and $110 billion for fiscal 2026.",
        "revenue",
        "Total revenue",
        "gaap",
        ("FY", 2026, None),
        (105_000_000_000.0, 110_000_000_000.0),
        "range",
        "USD",
        "USD",
    ),
    (
        "We expect revenue of C$1.2 billion to C$1.3 billion for fiscal 2026.",
        "revenue",
        "revenue",
        "gaap",
        ("FY", 2026, None),
        (1_200_000_000.0, 1_300_000_000.0),
        "range",
        "CAD",
        "CAD",
    ),
]


@pytest.mark.parametrize(
    (
        "text",
        "metric",
        "metric_text",
        "basis",
        "period",
        "bounds",
        "qualifier",
        "unit",
        "currency",
    ),
    PROSE_CASES,
)
def test_prose_patterns_produce_normalised_guidance_rows(
    text: str,
    metric: str,
    metric_text: str,
    basis: str,
    period: tuple[str, int, int | None],
    bounds: tuple[float | None, float | None],
    qualifier: str,
    unit: str,
    currency: str | None,
) -> None:
    ctx = make_ctx()
    frame = extract_regex(text, ctx)

    assert frame.columns == GUIDANCE_COLUMNS
    GuidanceSchema.validate(frame)
    assert frame.height == 1
    row = frame.row(0, named=True)
    assert row["metric"] == metric
    assert row["metric_text"] == metric_text
    assert row["basis"] == basis
    assert (row["period_type"], row["fiscal_year"], row["fiscal_quarter"]) == period
    if bounds[0] is None:
        assert row["low"] is None
    else:
        assert row["low"] == pytest.approx(bounds[0])
    if bounds[1] is None:
        assert row["high"] is None
    else:
        assert row["high"] == pytest.approx(bounds[1])
    assert row["qualifier"] == qualifier
    assert row["unit"] == unit
    assert row["currency"] == currency
    assert row["evidence"] == text
    assert row["source"] == "regex"
    assert row["extractor_version"] == REGEX_VERSION
    assert row["item_no"] == 1
    assert row["cik"] == ctx.cik
    assert row["accession"] == ctx.accession
    assert row["document"] == ctx.document
    assert row["acceptance_ts"] == ctx.acceptance_ts
    assert row["ts_imputed"] is ctx.ts_imputed


def test_ts_imputed_and_metadata_are_copied() -> None:
    ctx = make_ctx(ts_imputed=True)
    text = "We expect revenue of $10 billion for fiscal 2026."
    row = extract_regex(text, ctx).row(0, named=True)
    assert row["ts_imputed"] is True
    assert row["cik"] == "0000320193"
    assert row["accession"] == "0000320193-25-000080"
    assert row["document"] == "a8kexhibit991.htm"


def test_yearless_quarter_uses_the_issuer_fiscal_calendar() -> None:
    text = "We expect total revenue between $105 billion and $110 billion for the fourth quarter."
    apple = extract_regex(text, make_ctx(fiscal_year_end_month=9, document_date=date(2025, 7, 15)))
    assert apple.row(0, named=True)["fiscal_year"] == 2025
    assert apple.row(0, named=True)["fiscal_quarter"] == 4
    october = extract_regex(
        text, make_ctx(fiscal_year_end_month=10, document_date=date(2025, 8, 15))
    )
    assert october.row(0, named=True)["fiscal_year"] == 2025
    assert october.row(0, named=True)["fiscal_quarter"] == 4


TABLE_TEXT = (
    "Outlook for the First Quarter of Fiscal Year 2026\n"
    "Total revenue\t$105 billion to $110 billion\n"
    "Gross margin\t46.5%\n"
    "Operating income\t$1.0 billion\t$1.2 billion\n"
)


def test_outlook_table_rows_are_extracted_in_document_order() -> None:
    ctx = make_ctx()
    frame = extract_regex(TABLE_TEXT, ctx)
    GuidanceSchema.validate(frame)
    assert frame.height == 3
    rows = frame.to_dicts()
    assert [row["item_no"] for row in rows] == [1, 2, 3]
    assert [row["metric"] for row in rows] == ["revenue", "gross_margin", "operating_income"]
    assert all(row["period_type"] == "Q" and row["fiscal_year"] == 2026 for row in rows)
    assert all(row["fiscal_quarter"] == 1 for row in rows)
    assert (rows[0]["low"], rows[0]["high"]) == (105_000_000_000.0, 110_000_000_000.0)
    assert rows[0]["qualifier"] == "range"
    assert rows[1]["unit"] == "percent" and rows[1]["currency"] is None
    assert rows[1]["low"] == pytest.approx(46.5)
    assert rows[2]["low"] == pytest.approx(1_000_000_000.0)
    assert rows[2]["high"] == pytest.approx(1_200_000_000.0)
    assert rows[0]["evidence"] == "Total revenue\t$105 billion to $110 billion"
    assert rows[1]["evidence"] == "Gross margin\t46.5%"
    assert rows[2]["evidence"] == "Operating income\t$1.0 billion\t$1.2 billion"
    for row in rows:
        assert row["evidence"] in TABLE_TEXT


def test_outlook_table_with_header_cells_and_separate_value_columns() -> None:
    text = (
        "Outlook\tFiscal 2026\n"
        "Total revenue\t$105 billion\t$110 billion\n"
        "Adjusted EPS\t$9.25\t$9.65\n"
    )
    frame = extract_regex(text, make_ctx())
    GuidanceSchema.validate(frame)
    assert frame.height == 2
    rows = frame.to_dicts()
    assert rows[0]["metric"] == "revenue"
    assert rows[0]["unit"] == "USD"
    assert rows[0]["low"] == pytest.approx(105_000_000_000.0)
    assert rows[0]["high"] == pytest.approx(110_000_000_000.0)
    assert rows[0]["qualifier"] == "range"
    assert rows[1]["metric"] == "eps_adjusted"
    assert rows[1]["basis"] == "non_gaap"
    assert rows[1]["unit"] == "USD/shares"
    assert rows[1]["low"] == pytest.approx(9.25)
    assert rows[1]["high"] == pytest.approx(9.65)


def test_outlook_table_uses_a_units_note_and_shared_scale() -> None:
    text = (
        "Outlook for fiscal 2026\n($ in millions)\nRevenue\t105,000\t110,000\nGross margin\t46.5%\n"
    )
    frame = extract_regex(text, make_ctx())
    GuidanceSchema.validate(frame)
    assert frame.height == 2
    rows = frame.to_dicts()
    assert rows[0]["metric"] == "revenue"
    assert rows[0]["unit"] == "USD"
    assert rows[0]["low"] == pytest.approx(105_000_000_000.0)
    assert rows[0]["high"] == pytest.approx(110_000_000_000.0)
    assert rows[1]["unit"] == "percent"
    assert rows[1]["low"] == pytest.approx(46.5)


def test_outlook_table_row_with_inline_outlook_label() -> None:
    text = "2018 adjusted earnings per share outlook\t$3.02 - $3.15\n"
    frame = extract_regex(text, make_ctx())
    GuidanceSchema.validate(frame)
    assert frame.height == 1
    row = frame.row(0, named=True)
    assert row["metric"] == "eps_adjusted"
    assert row["basis"] == "non_gaap"
    assert row["period_type"] == "FY"
    assert row["fiscal_year"] == 2018
    assert row["unit"] == "USD/shares"
    assert row["low"] == pytest.approx(3.02)
    assert row["high"] == pytest.approx(3.15)


GUARD_TEXTS = [
    "Revenue was $100 billion for fiscal 2026.",
    "The Company reported revenue of $100 billion for fiscal 2026.",
    "Revenue increased 10% to $110 billion for fiscal 2026.",
    "The company posted adjusted EPS of $9.25 for fiscal 2026.",
    "Revenue guidance of $100 billion was reported for fiscal 2026.",
    "Gross margin fell to 40% for the first quarter of fiscal 2026.",
    "Analysts expect revenue of $105 billion to $110 billion for fiscal 2026.",
    "According to consensus estimates, revenue is expected to grow 10% to 12% for fiscal 2026.",
    "The Street expects total revenue of $105 billion to $110 billion for fiscal 2026.",
    "Total revenue is expected to be $105 billion for fiscal 2026, according to analysts.",
    "This release includes forward-looking statements; actual results may differ.",
    "The Company expects revenue of $105 billion for the second half of fiscal 2026.",
    "The Company expects revenue of $105 billion.",
]


@pytest.mark.parametrize("text", GUARD_TEXTS)
def test_historical_analyst_and_unparseable_period_guards_skip_text(text: str) -> None:
    frame = extract_regex(text, make_ctx())
    GuidanceSchema.validate(frame)
    assert frame.height == 0


def test_bullet_guidance_section_inherits_period_and_reads_verbless_clauses() -> None:
    text = (
        "Outlook for fiscal 2027:\n"
        "•\trevenue between $10 billion and $12 billion\n"
        "•\toperating margin of approximately 20%\n"
        "•\tadjusted EPS of at least $3.00\n"
    )
    frame = extract_regex(text, make_ctx())
    GuidanceSchema.validate(frame)
    assert frame.height == 3
    rows = frame.to_dicts()
    assert [row["metric"] for row in rows] == ["revenue", "operating_margin", "eps_adjusted"]
    assert all(row["period_type"] == "FY" and row["fiscal_year"] == 2027 for row in rows)
    assert (rows[0]["low"], rows[0]["high"]) == (10_000_000_000.0, 12_000_000_000.0)
    assert rows[1]["qualifier"] == "approximately"
    assert rows[1]["unit"] == "percent"
    assert rows[2]["qualifier"] == "at_least"
    assert rows[2]["low"] == pytest.approx(3.0)
    assert rows[2]["high"] is None
    assert rows[2]["unit"] == "USD/shares"


def test_guidance_link_words_fiscal_year_ending_and_in_a_range_phrasing() -> None:
    ending = (
        "For the fiscal year ending June 30, 2027, the company has issued guidance for "
        "earnings per share in the range of $2.00 to $2.50."
    )
    row = extract_regex(ending, make_ctx()).row(0, named=True)
    assert row["metric"] == "eps_diluted"
    assert (row["period_type"], row["fiscal_year"]) == ("FY", 2027)
    assert row["unit"] == "USD/shares"
    assert (row["low"], row["high"]) == (2.0, 2.5)

    increased = (
        "Revenue guidance has been increased to be in the range of $8 billion to $9 billion "
        "for fiscal 2027."
    )
    row = extract_regex(increased, make_ctx()).row(0, named=True)
    assert row["metric"] == "revenue"
    assert row["fiscal_year"] == 2027
    assert (row["low"], row["high"]) == (8_000_000_000.0, 9_000_000_000.0)

    passive = (
        "Adjusted EBITDA is expected to be in a range of $1 billion to $2 billion for fiscal 2027."
    )
    row = extract_regex(passive, make_ctx()).row(0, named=True)
    assert row["metric"] == "ebitda_adjusted"
    assert row["basis"] == "non_gaap"
    assert (row["low"], row["high"]) == (1_000_000_000.0, 2_000_000_000.0)


def test_table_rows_with_leading_year_and_quarter_labels() -> None:
    text = (
        "Outlook\n"
        "2027 Operating Expenses\t$50 million to $60 million\n"
        "1Q27 Revenue\t$7 million to $8 million\n"
    )
    frame = extract_regex(text, make_ctx())
    GuidanceSchema.validate(frame)
    assert frame.height == 2
    first, second = frame.to_dicts()
    assert first["metric"] == "other"
    assert (first["period_type"], first["fiscal_year"]) == ("FY", 2027)
    assert (first["low"], first["high"]) == (50_000_000.0, 60_000_000.0)
    assert second["metric"] == "revenue"
    assert (second["period_type"], second["fiscal_year"], second["fiscal_quarter"]) == (
        "Q",
        2027,
        1,
    )


def test_basis_phrase_direction_plus_minus_and_trailing_passive() -> None:
    adjusted = (
        "We expect diluted earnings per share of $1.20 to $1.40 on an adjusted basis "
        "for fiscal 2027."
    )
    row = extract_regex(adjusted, make_ctx()).row(0, named=True)
    assert row["metric"] == "eps_adjusted"
    assert row["basis"] == "non_gaap"
    assert (row["low"], row["high"]) == (1.2, 1.4)

    down = "The company expects sales to be down 4% to 6% for fiscal 2027."
    row = extract_regex(down, make_ctx()).row(0, named=True)
    assert row["metric"] == "revenue"
    assert (row["low"], row["high"]) == (-6.0, -4.0)
    assert row["unit"] == "percent"

    plus_minus = "We are forecasting revenue of $2.0 billion, +/- $50 million for fiscal 2027."
    row = extract_regex(plus_minus, make_ctx()).row(0, named=True)
    assert row["low"] == pytest.approx(1_950_000_000.0)
    assert row["high"] == pytest.approx(2_050_000_000.0)

    trailing = "In 2027, capital expenditures of about $1 billion are anticipated."
    row = extract_regex(trailing, make_ctx()).row(0, named=True)
    assert row["metric"] == "capex"
    assert row["qualifier"] == "approximately"
    assert row["low"] == pytest.approx(1_000_000_000.0)
    assert row["fiscal_year"] == 2027


def test_table_non_gaap_context_selects_adjusted_eps() -> None:
    text = (
        "The following table summarizes our non-GAAP financial guidance for fiscal 2027.\n"
        "Earnings per Share\t$2.00\t$2.50\n"
    )
    row = extract_regex(text, make_ctx()).row(0, named=True)
    assert row["metric"] == "eps_adjusted"
    assert row["basis"] == "non_gaap"
    assert row["unit"] == "USD/shares"
    assert row["fiscal_year"] == 2027


def test_comparison_guard_skips_historical_bullet() -> None:
    text = (
        "Outlook for fiscal 2027\n•\tAdjusted EPS of $2.00 compared to $1.50 in the prior year.\n"
    )
    assert extract_regex(text, make_ctx()).height == 0


def test_guard_does_not_remove_a_valid_guidance_sentence_in_the_same_text() -> None:
    text = (
        "Revenue was $100 billion for fiscal 2026. "
        "Analysts expect revenue of $101 billion for fiscal 2026. "
        "We expect revenue of $105 billion to $110 billion for fiscal 2026."
    )
    frame = extract_regex(text, make_ctx())
    assert frame.height == 1
    row = frame.row(0, named=True)
    assert row["metric"] == "revenue"
    assert row["low"] == pytest.approx(105_000_000_000.0)
    assert row["evidence"] == "We expect revenue of $105 billion to $110 billion for fiscal 2026."


def test_empty_text_returns_a_valid_empty_frame() -> None:
    frame = extract_regex("", make_ctx())
    assert frame.height == 0
    assert frame.columns == GUIDANCE_COLUMNS
    GuidanceSchema.validate(frame)


_ORDER_POOL = [
    "The Company expects total revenue of $105 billion to $110 billion for fiscal 2026.",
    "We anticipate gross margin of approximately 46.5% for the first quarter of fiscal 2026.",
    "Adjusted EPS guidance of $9.25 to $9.65 for fiscal 2026.",
    "Revenue is expected to grow 10% to 12% for fiscal 2026.",
]


@settings(max_examples=60, deadline=None)
@given(sentences=st.lists(st.sampled_from(_ORDER_POOL), min_size=1, max_size=6))
def test_regex_output_is_order_stable_and_evidence_is_verbatim_substring(
    sentences: list[str],
) -> None:
    text = " ".join(sentences)
    ctx = make_ctx()
    first = extract_regex(text, ctx)
    second = extract_regex(text, ctx)
    assert first.equals(second)
    GuidanceSchema.validate(first)
    assert first.height == len(sentences)
    assert first["item_no"].to_list() == list(range(1, len(sentences) + 1))
    for row in first.iter_rows(named=True):
        evidence = row["evidence"]
        assert isinstance(evidence, str)
        assert 1 <= len(evidence) <= 500
        assert evidence in text
