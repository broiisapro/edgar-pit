"""Tests for the guidance normaliser (decision A-47)."""

from __future__ import annotations

import math
from datetime import date

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from edgarpit.guidance.normalize import (
    PeriodRef,
    normalize_amount,
    normalize_metric,
    parse_period,
)
from edgarpit.schemas import (
    GUIDANCE_BASES,
    GUIDANCE_CURRENCIES,
    GUIDANCE_METRICS,
    GUIDANCE_PERIOD_TYPES,
    GUIDANCE_UNITS,
)

MINUS_SIGN = "\u2212"

AMOUNT_CASES = [
    ("$1.2", "billion", "currency", (1.2e9, "USD", "USD")),
    ("$1.2", "billion", "USD", (1.2e9, "USD", "USD")),
    ("1.2", "billion", "USD", (1.2e9, "USD", "USD")),
    ("$1.2", "million", "currency", (1.2e6, "USD", "USD")),
    ("$1.2", "thousand", "currency", (1.2e3, "USD", "USD")),
    ("$1.2", "k", "currency", (1.2e3, "USD", "USD")),
    ("$1.2", "K", "currency", (1.2e3, "USD", "USD")),
    ("$1.2", "M", "currency", (1.2e6, "USD", "USD")),
    ("$1.2", "mm", "currency", (1.2e6, "USD", "USD")),
    ("$1.2", "B", "currency", (1.2e9, "USD", "USD")),
    ("$1.2", "bn", "currency", (1.2e9, "USD", "USD")),
    ("$1.2", "millions", "currency", (1.2e6, "USD", "USD")),
    ("$1.2", "billions", "currency", (1.2e9, "USD", "USD")),
    ("$1.2", "thousands", "USD", (1.2e3, "USD", "USD")),
    ("1,250", "thousands", "USD", (1_250_000.0, "USD", "USD")),
    ("$1,250.5", "million", "currency", (1_250_500_000.0, "USD", "USD")),
    ("1,250", None, "USD", (1250.0, "USD", "USD")),
    (f"{MINUS_SIGN}0.50", None, "USD", (-0.5, "USD", "USD")),
    ("-0.50", None, "USD", (-0.5, "USD", "USD")),
    ("(0.50)", None, "USD", (-0.5, "USD", "USD")),
    ("($1.2)", None, "currency", (-1.2, "USD", "USD")),
    ("$-1.2", None, "currency", (-1.2, "USD", "USD")),
    ("- $1.2", None, "currency", (-1.2, "USD", "USD")),
    ("US$1.2", None, "currency", (1.2, "USD", "USD")),
    ("C$1.2", None, "currency", (1.2, "CAD", "CAD")),
    ("CAD 1.2", None, "currency", (1.2, "CAD", "CAD")),
    ("1.2 USD", None, "currency", (1.2, "USD", "USD")),
    ("1.2 CAD", None, "currency", (1.2, "CAD", "CAD")),
    ("1.2", None, "CAD", (1.2, "CAD", "CAD")),
    ("$1.20", None, "USD/shares", (1.2, "USD/shares", "USD")),
    ("C$1.20", None, "CAD/shares", (1.2, "CAD/shares", "CAD")),
    ("1.5", None, "CAD/shares", (1.5, "CAD/shares", "CAD")),
    ("42.5%", None, "percent", (42.5, "percent", None)),
    ("42.5%", None, "currency", (42.5, "percent", None)),
    ("42.5", None, "percent", (42.5, "percent", None)),
    ("(42.5%)", None, "percent", (-42.5, "percent", None)),
    ("42.5 percent", None, "percent", (42.5, "percent", None)),
]


@pytest.mark.parametrize(("value", "scale", "hint", "expected"), AMOUNT_CASES)
def test_normalize_amount_table(
    value: str, scale: str | None, hint: str, expected: tuple[float, str, str | None]
) -> None:
    amount, unit, currency = normalize_amount(value, scale, hint)
    assert amount == pytest.approx(expected[0])
    assert (unit, currency) == (expected[1], expected[2])


BAD_AMOUNTS = [
    ("abc", None, "USD"),
    ("1,25", None, "USD"),
    ("", None, "USD"),
    ("$1.2", "billionz", "currency"),
    ("$1.2", None, "EUR"),
    ("1.2", None, "currency"),
    ("$1.2", None, "CAD"),
    ("C$1.2", None, "USD"),
    ("42.5%", None, "USD"),
    ("$1.2", None, "percent"),
    ("$1.2%", None, "currency"),
]


@pytest.mark.parametrize(("value", "scale", "hint"), BAD_AMOUNTS)
def test_normalize_amount_rejects_bad_inputs(value: str, scale: str | None, hint: str) -> None:
    with pytest.raises(ValueError):
        normalize_amount(value, scale, hint)


SCALE_ROUND_TRIPS = [
    ("thousand", 10**3),
    ("thousands", 10**3),
    ("k", 10**3),
    ("million", 10**6),
    ("millions", 10**6),
    ("M", 10**6),
    ("mm", 10**6),
    ("billion", 10**9),
    ("billions", 10**9),
    ("B", 10**9),
    ("bn", 10**9),
]


@settings(max_examples=100, deadline=None)
@given(
    whole=st.integers(min_value=0, max_value=999_999),
    cents=st.integers(min_value=0, max_value=99),
    scale=st.sampled_from(SCALE_ROUND_TRIPS),
    style=st.sampled_from(("positive", "minus", "unicode-minus", "parentheses")),
)
def test_amount_round_trip_formats_a_number_with_a_scale_word(
    whole: int, cents: int, scale: tuple[str, int], style: str
) -> None:
    word, factor = scale
    magnitude = f"{whole:,}.{cents:02d}"
    if style == "positive":
        value = f"${magnitude}"
        sign = 1
    elif style == "minus":
        value = f"-${magnitude}"
        sign = -1
    elif style == "unicode-minus":
        value = f"{MINUS_SIGN}${magnitude}"
        sign = -1
    else:
        value = f"(${magnitude})"
        sign = -1
    amount, unit, currency = normalize_amount(value, word, "currency")
    expected = sign * (whole + cents / 100) * factor
    assert math.isclose(amount, expected, rel_tol=1e-12, abs_tol=1e-9)
    assert (unit, currency) == ("USD", "USD")


PERIOD_CASES = [
    ("fiscal 2027", 9, date(2025, 10, 30), PeriodRef("FY", 2027, None)),
    ("fiscal year 2027", 12, date(2025, 11, 15), PeriodRef("FY", 2027, None)),
    ("full year 2026", 12, date(2025, 11, 15), PeriodRef("FY", 2026, None)),
    ("full-year 2026", 10, date(2025, 11, 15), PeriodRef("FY", 2026, None)),
    ("FY27", 12, date(2025, 11, 15), PeriodRef("FY", 2027, None)),
    ("FY 2027", 9, date(2025, 10, 30), PeriodRef("FY", 2027, None)),
    ("FY2027", 10, date(2025, 11, 15), PeriodRef("FY", 2027, None)),
    ("the fourth quarter", 12, date(2025, 11, 15), PeriodRef("Q", 2025, 4)),
    ("fourth quarter", 9, date(2025, 7, 15), PeriodRef("Q", 2025, 4)),
    ("the fourth quarter", 9, date(2025, 10, 30), PeriodRef("Q", 2026, 4)),
    ("the first quarter", 10, date(2025, 11, 15), PeriodRef("Q", 2026, 1)),
    ("the second quarter", 10, date(2026, 2, 15), PeriodRef("Q", 2026, 2)),
    ("the third quarter", 10, date(2026, 5, 15), PeriodRef("Q", 2026, 3)),
    ("Q1 fiscal 2027", 9, date(2025, 10, 30), PeriodRef("Q", 2027, 1)),
    ("Q1 fiscal 2027", 12, date(2025, 11, 15), PeriodRef("Q", 2027, 1)),
    ("Q1 fiscal 2027", 10, date(2025, 11, 15), PeriodRef("Q", 2027, 1)),
    ("Q1 FY27", 9, date(2025, 10, 30), PeriodRef("Q", 2027, 1)),
    ("first quarter of fiscal 2027", 12, date(2025, 11, 15), PeriodRef("Q", 2027, 1)),
    ("the second quarter of 2026", 9, date(2025, 10, 30), PeriodRef("Q", 2026, 2)),
    ("3rd quarter 2026", 12, date(2025, 11, 15), PeriodRef("Q", 2026, 3)),
    ("Q4 2026", 9, date(2025, 10, 30), PeriodRef("Q", 2026, 4)),
    ("the second half", 12, date(2025, 11, 15), None),
    ("the second half of 2026", 9, date(2025, 10, 30), None),
    ("first half of fiscal 2027", 12, date(2025, 11, 15), None),
    ("H1 2026", 9, date(2025, 10, 30), None),
    ("half-year 2026", 9, date(2025, 10, 30), None),
    ("soon", 9, date(2025, 10, 30), None),
    ("", 9, date(2025, 10, 30), None),
    ("next quarter", 9, date(2025, 10, 30), PeriodRef("Q", 2026, 2)),
    ("next quarter", 9, date(2025, 7, 31), PeriodRef("Q", 2026, 1)),
    ("next quarter", 12, date(2025, 11, 15), PeriodRef("Q", 2026, 1)),
    ("next quarter", 12, date(2026, 2, 15), PeriodRef("Q", 2026, 2)),
    ("next quarter", 10, date(2025, 11, 15), PeriodRef("Q", 2026, 2)),
    ("next quarter", 10, date(2025, 8, 15), PeriodRef("Q", 2026, 1)),
    ("this quarter", 9, date(2025, 10, 30), PeriodRef("Q", 2026, 1)),
    ("last quarter", 9, date(2025, 10, 30), PeriodRef("Q", 2025, 4)),
    ("last quarter", 9, date(2026, 1, 15), PeriodRef("Q", 2026, 1)),
    ("next year", 9, date(2025, 10, 30), PeriodRef("FY", 2027, None)),
    ("this year", 9, date(2025, 10, 30), PeriodRef("FY", 2026, None)),
    ("next fiscal year", 10, date(2025, 11, 15), PeriodRef("FY", 2027, None)),
    ("this fiscal year", 12, date(2025, 11, 15), PeriodRef("FY", 2025, None)),
]


@pytest.mark.parametrize(("text", "end_month", "document_date", "expected"), PERIOD_CASES)
def test_parse_period_table(
    text: str, end_month: int, document_date: date, expected: PeriodRef | None
) -> None:
    assert (
        parse_period(text, fiscal_year_end_month=end_month, document_date=document_date) == expected
    )


@pytest.mark.parametrize("end_month", [0, 13, -1])
def test_parse_period_rejects_an_invalid_fiscal_year_end_month(end_month: int) -> None:
    with pytest.raises(ValueError, match="fiscal_year_end_month"):
        parse_period(
            "fiscal 2027",
            fiscal_year_end_month=end_month,
            document_date=date(2025, 1, 1),
        )


METRIC_CASES = [
    ("net sales", ("revenue", "gaap")),
    ("revenues", ("revenue", "gaap")),
    ("total revenue", ("revenue", "gaap")),
    ("Total Revenues", ("revenue", "gaap")),
    ("net revenue", ("revenue", "gaap")),
    ("adjusted EPS", ("eps_adjusted", "non_gaap")),
    ("non-GAAP EPS", ("eps_adjusted", "non_gaap")),
    ("adjusted diluted earnings per share", ("eps_adjusted", "non_gaap")),
    ("Non-GAAP diluted EPS", ("eps_adjusted", "non_gaap")),
    ("diluted EPS", ("eps_diluted", "gaap")),
    ("GAAP EPS", ("eps_diluted", "gaap")),
    ("GAAP diluted EPS", ("eps_diluted", "gaap")),
    ("diluted earnings per share", ("eps_diluted", "gaap")),
    ("net income per diluted share", ("eps_diluted", "gaap")),
    ("gross margin", ("gross_margin", "gaap")),
    ("gross margin %", ("gross_margin", "gaap")),
    ("gross profit margin", ("gross_margin", "gaap")),
    ("Gross margin percentage", ("gross_margin", "gaap")),
    ("adjusted gross margin", ("gross_margin", "non_gaap")),
    ("operating margin", ("operating_margin", "gaap")),
    ("operating profit margin", ("operating_margin", "gaap")),
    ("operating income", ("operating_income", "gaap")),
    ("income from operations", ("operating_income", "gaap")),
    ("non-GAAP operating income", ("operating_income", "non_gaap")),
    ("net income", ("net_income", "gaap")),
    ("net earnings", ("net_income", "gaap")),
    ("adjusted net income", ("net_income", "non_gaap")),
    ("adjusted EBITDA", ("ebitda_adjusted", "non_gaap")),
    ("EBITDA", ("ebitda_adjusted", "non_gaap")),
    ("capital expenditures", ("capex", "gaap")),
    ("capex", ("capex", "gaap")),
    ("free cash flow", ("free_cash_flow", "non_gaap")),
    ("adjusted free cash flow", ("free_cash_flow", "non_gaap")),
    ("FCF", ("free_cash_flow", "non_gaap")),
    ("backlog", ("other", "unspecified")),
    ("bookings", ("other", "unspecified")),
    ("same-store sales", ("other", "unspecified")),
    ("segment operating margin", ("other", "unspecified")),
    ("", ("other", "unspecified")),
]


@pytest.mark.parametrize(("label", "expected"), METRIC_CASES)
def test_normalize_metric_table(label: str, expected: tuple[str, str]) -> None:
    assert normalize_metric(label) == expected


def test_every_guidance_enum_value_is_reachable_from_the_normaliser() -> None:
    produced_metrics = {expected[0] for _, expected in METRIC_CASES}
    produced_bases = {expected[1] for _, expected in METRIC_CASES}
    assert produced_metrics == set(GUIDANCE_METRICS)
    assert produced_bases == set(GUIDANCE_BASES)

    produced_units = {expected[1] for _, _, _, expected in AMOUNT_CASES}
    produced_currencies = {
        expected[2] for _, _, _, expected in AMOUNT_CASES if expected[2] is not None
    }
    assert produced_units == set(GUIDANCE_UNITS)
    assert produced_currencies == set(GUIDANCE_CURRENCIES)

    period_results = [expected for _, _, _, expected in PERIOD_CASES if expected is not None]
    assert {ref.period_type for ref in period_results} == set(GUIDANCE_PERIOD_TYPES)
    assert {
        ref.fiscal_quarter
        for ref in period_results
        if ref.period_type == "Q" and ref.fiscal_quarter is not None
    } == {1, 2, 3, 4}
