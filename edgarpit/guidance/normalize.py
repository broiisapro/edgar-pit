"""Normalise guidance amounts, fiscal periods and metric labels (decision A-47).

These three functions are the shared normaliser for the LLM extractor and the
regex baseline: amounts become whole units (or USD/shares, CAD/shares or
percent points) with currency and unit, periods become a fiscal year and
optional fiscal quarter in the issuer's fiscal calendar, and free-text metric
labels map to the A-45 metric enum and a basis.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal


@dataclass(frozen=True)
class PeriodRef:
    """A guidance period in an issuer's fiscal calendar.

    ``period_type`` is ``FY`` or ``Q``; ``fiscal_year`` is the fiscal year
    number (the calendar year in which the issuer's fiscal year ends, so Apple's
    year ending September 2026 is fiscal 2026) and ``fiscal_quarter`` is 1-4 for
    a quarter and ``None`` for a full year.
    """

    period_type: Literal["FY", "Q"]
    fiscal_year: int
    fiscal_quarter: int | None = None


def normalize_amount(
    value: str, scale: str | None, unit_hint: str
) -> tuple[float, str, str | None]:
    """Normalise a written amount into ``(amount, unit, currency)``.

    ``value`` is the number as written (for example ``"$1.2"``, ``"1,250"``,
    ``"(0.50)"`` or ``"42.5%"``), ``scale`` an optional scale word such as
    ``thousand``, ``million``, ``billion``, ``k``, ``M``, ``B``, ``bn`` or
    ``mm`` (``None`` when there is none), and ``unit_hint`` the unit context
    from the extractor or normaliser (for example ``"USD"``, ``"CAD"``,
    ``"USD/shares"``, ``"percent"`` or ``"currency"``). Returns ``amount`` in
    whole units (never thousands or millions; unicode minus and parentheses are
    negative; a percentage becomes percent points, ``42.5`` for 42.5 %), the
    A-45 ``unit`` (``USD``, ``CAD``, ``USD/shares``, ``CAD/shares`` or
    ``percent``) and the ``currency`` (``USD`` or ``CAD``, or ``None`` exactly
    when the unit is ``percent``). Per-share amounts keep their unit family as
    written. Raises ``ValueError`` for an unparseable number, an unknown scale
    or unit, or an ambiguous currency.
    """
    raise NotImplementedError("normalize_amount is not implemented yet")


def parse_period(text: str, *, fiscal_year_end_month: int, document_date: date) -> PeriodRef | None:
    """Parse a guidance period from ``text`` in the issuer's fiscal calendar.

    ``text`` is the period wording from the document (for example ``"fiscal
    2027"``, ``"fiscal year 2027"``, ``"full year 2026"``, ``"FY27"``, ``"the
    fourth quarter"``, ``"Q1 fiscal 2027"``, ``"the second half"`` or ``"next
    quarter"``); ``fiscal_year_end_month`` is the issuer's fiscal year-end
    month (1-12; for example 9 for Apple and 10 for the Canadian October filer)
    and ``document_date`` is the date the document was published (the filing's
    acceptance date in New York, a ``datetime.date``). Returns a
    :class:`PeriodRef` with the fiscal year numbered by the calendar year in
    which the fiscal year ends (Apple's October-December 2025 quarter is Q1
    fiscal 2026), ``None`` for wording without a usable period (the second
    half, an unparseable period, or a half/other period that is out of scope),
    and resolves ``"next quarter"`` and similar relative wording from
    ``document_date`` and the fiscal calendar. Raises ``ValueError`` for an
    invalid ``fiscal_year_end_month`` outside 1-12.
    """
    raise NotImplementedError("parse_period is not implemented yet")


def normalize_metric(label: str) -> tuple[str, str]:
    """Map a document metric label to ``(metric, basis)``.

    ``label`` is the document's own wording (for example ``"net sales"``,
    ``"adjusted EPS"``, ``"GAAP diluted EPS"``, ``"gross margin"`` or
    ``"capital expenditures"``). Returns the A-45 ``metric`` enum value
    (``revenue``, ``eps_diluted``, ``eps_adjusted``, ``gross_margin``,
    ``operating_margin``, ``operating_income``, ``net_income``,
    ``ebitda_adjusted``, ``capex``, ``free_cash_flow`` or ``other``) and the
    ``basis`` (``gaap``, ``non_gaap`` or ``unspecified``) using the documented
    synonym table. Raises ``NotImplementedError`` until implemented.
    """
    raise NotImplementedError("normalize_metric is not implemented yet")
