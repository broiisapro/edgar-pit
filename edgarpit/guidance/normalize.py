"""Normalise guidance amounts, fiscal periods and metric labels (decision A-47).

These three functions are the shared normaliser for the LLM extractor and the
regex baseline: amounts become whole units (or USD/shares, CAD/shares or
percent points) with currency and unit, periods become a fiscal year and
optional fiscal quarter in the issuer's fiscal calendar, and free-text metric
labels map to the A-45 metric enum and a basis.

Metric synonym table used by :func:`normalize_metric` (matching ignores case,
punctuation and filler words, and strips the basis markers ``non-GAAP``,
``non GAAP``, ``adjusted`` and ``GAAP`` before matching):

===================  =============================  ==========================
label words          metric                         default basis
===================  =============================  ==========================
revenue, revenues,   ``revenue``                    ``gaap``
net sales, net
revenue(s), total
revenue(s), total
sales, sales
revenue
EPS, earnings per    ``eps_diluted``                ``gaap``
share, diluted EPS,
diluted earnings
per share, net
income per share
(and adjusted/non-
GAAP variants)       ``eps_adjusted``               ``non_gaap``
gross margin,        ``gross_margin``               ``gaap``
gross profit
margin, gross
margin percentage
operating margin,    ``operating_margin``           ``gaap``
operating profit
margin
operating income,    ``operating_income``           ``gaap``
income from
operations,
operating profit
net income, net      ``net_income``                 ``gaap``
earnings, net
profit
EBITDA               ``ebitda_adjusted``            ``non_gaap``
capital              ``capex``                      ``gaap``
expenditures,
capital spending,
capex
free cash flow, FCF  ``free_cash_flow``             ``non_gaap``
anything else        ``other``                      ``unspecified``
===================  =============================  ==========================

A label containing ``adjusted`` or a non-GAAP marker takes ``non_gaap`` for
any recognised metric (and ``eps_adjusted`` for an EPS label); an explicit
``GAAP`` marker takes ``gaap``. Unknown labels always return
``("other", "unspecified")``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Literal

_SCALE_FACTORS: dict[str, int] = {
    "thousand": 10**3,
    "thousands": 10**3,
    "k": 10**3,
    "million": 10**6,
    "millions": 10**6,
    "m": 10**6,
    "mm": 10**6,
    "billion": 10**9,
    "billions": 10**9,
    "b": 10**9,
    "bn": 10**9,
}

_MINUS_SIGN = "\u2212"
_NUMBER = r"(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)"
_CURRENCY_TOKEN = r"US\$|C\$|\$|USD|CAD"
_VALUE_RE = re.compile(
    rf"^\s*(?P<sign1>[+\-{_MINUS_SIGN}])?\s*(?P<cur1>{_CURRENCY_TOKEN})?\s*"
    rf"(?P<sign2>[+\-{_MINUS_SIGN}])?\s*(?P<number>{_NUMBER})\s*"
    rf"(?P<cur2>{_CURRENCY_TOKEN})?\s*(?P<pct>%|percent)?\s*$",
    re.IGNORECASE,
)

_QUARTER_NUMBER_RE = re.compile(r"\bq\s*([1-4])\b", re.IGNORECASE)
_QUARTER_ORDINAL_RE = re.compile(
    r"\b(first|second|third|fourth|1st|2nd|3rd|4th)[-\s]+quarter\b", re.IGNORECASE
)
_ORDINAL_QUARTERS = {
    "first": 1,
    "1st": 1,
    "second": 2,
    "2nd": 2,
    "third": 3,
    "3rd": 3,
    "fourth": 4,
    "4th": 4,
}
_HALF_RE = re.compile(
    r"\b(?:first|second|1st|2nd)[-\s]+half\b|\bhalf[-\s]?year\b|\bh[12]\b",
    re.IGNORECASE,
)
_FY_TOKEN_RE = re.compile(r"\bfy\s*'?(\d{4}|\d{2})\b", re.IGNORECASE)
_FISCAL_YEAR_RE = re.compile(r"\bfiscal(?:\s+year)?\s+(\d{4})\b", re.IGNORECASE)
_FULL_YEAR_RE = re.compile(r"\bfull[-\s]?year(?:\s+(\d{4}))?\b", re.IGNORECASE)
_STANDALONE_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_NEXT_QUARTER_RE = re.compile(r"\bnext\s+(?:fiscal\s+)?quarter\b", re.IGNORECASE)
_CURRENT_QUARTER_RE = re.compile(r"\b(?:this|current)\s+(?:fiscal\s+)?quarter\b", re.IGNORECASE)
_PREVIOUS_QUARTER_RE = re.compile(
    r"\b(?:previous|prior|last)\s+(?:fiscal\s+)?quarter\b", re.IGNORECASE
)
_NEXT_YEAR_RE = re.compile(r"\bnext\s+(?:fiscal\s+)?year\b", re.IGNORECASE)
_CURRENT_YEAR_RE = re.compile(r"\b(?:this|current)\s+(?:fiscal\s+)?year\b", re.IGNORECASE)

_STOP_WORDS = frozenset({"a", "an", "the", "of", "for", "in", "on", "to", "and", "or", "as"})
_METRIC_ALIASES: dict[tuple[str, ...], tuple[str, str]] = {
    ("revenue",): ("revenue", "gaap"),
    ("revenues",): ("revenue", "gaap"),
    ("net", "sales"): ("revenue", "gaap"),
    ("net", "revenue"): ("revenue", "gaap"),
    ("net", "revenues"): ("revenue", "gaap"),
    ("net", "sales", "revenue"): ("revenue", "gaap"),
    ("total", "revenue"): ("revenue", "gaap"),
    ("total", "revenues"): ("revenue", "gaap"),
    ("total", "sales"): ("revenue", "gaap"),
    ("sales",): ("revenue", "gaap"),
    ("sales", "revenue"): ("revenue", "gaap"),
    ("sales", "revenues"): ("revenue", "gaap"),
    ("gross", "margin"): ("gross_margin", "gaap"),
    ("gross", "margins"): ("gross_margin", "gaap"),
    ("gross", "profit", "margin"): ("gross_margin", "gaap"),
    ("gross", "margin", "percentage"): ("gross_margin", "gaap"),
    ("gross", "margin", "percent"): ("gross_margin", "gaap"),
    ("gross", "margin", "rate"): ("gross_margin", "gaap"),
    ("operating", "margin"): ("operating_margin", "gaap"),
    ("operating", "margins"): ("operating_margin", "gaap"),
    ("operating", "profit", "margin"): ("operating_margin", "gaap"),
    ("operating", "income", "margin"): ("operating_margin", "gaap"),
    ("operating", "margin", "percentage"): ("operating_margin", "gaap"),
    ("operating", "margin", "rate"): ("operating_margin", "gaap"),
    ("operating", "income"): ("operating_income", "gaap"),
    ("income", "from", "operations"): ("operating_income", "gaap"),
    ("operating", "profit"): ("operating_income", "gaap"),
    ("operating", "earnings"): ("operating_income", "gaap"),
    ("net", "income"): ("net_income", "gaap"),
    ("net", "earnings"): ("net_income", "gaap"),
    ("net", "profit"): ("net_income", "gaap"),
    ("ebitda",): ("ebitda_adjusted", "non_gaap"),
    ("capital", "expenditures"): ("capex", "gaap"),
    ("capital", "expenditure"): ("capex", "gaap"),
    ("capex",): ("capex", "gaap"),
    ("capital", "spending"): ("capex", "gaap"),
    ("free", "cash", "flow"): ("free_cash_flow", "non_gaap"),
    ("free", "cash", "flows"): ("free_cash_flow", "non_gaap"),
    ("fcf",): ("free_cash_flow", "non_gaap"),
}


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


def _scale_factor(scale: str | None) -> Decimal:
    """Return the multiplier for a scale word; ``None`` or blank means one."""
    if scale is None:
        return Decimal(1)
    key = scale.strip().lower()
    if not key:
        return Decimal(1)
    factor = _SCALE_FACTORS.get(key)
    if factor is None:
        raise ValueError(f"unknown scale {scale!r}")
    return Decimal(factor)


def _parse_unit_hint(unit_hint: str) -> tuple[str, str | None, bool]:
    """Return ``(kind, currency, per_share)`` for a unit hint."""
    key = " ".join(unit_hint.strip().lower().split())
    if key in ("", "currency"):
        return ("generic", None, False)
    if key == "percent":
        return ("percent", None, False)
    if key in ("usd", "us$"):
        return ("currency", "USD", False)
    if key in ("cad", "c$"):
        return ("currency", "CAD", False)
    if key in ("usd/shares", "usd/share", "usd per share"):
        return ("currency", "USD", True)
    if key in ("cad/shares", "cad/share", "cad per share"):
        return ("currency", "CAD", True)
    raise ValueError(f"unknown unit {unit_hint!r}")


def _currency_token(token: str) -> str:
    """Return the ISO currency of a value's currency token."""
    upper = token.upper()
    if upper in ("$", "US$", "USD"):
        return "USD"
    if upper in ("C$", "CAD"):
        return "CAD"
    raise ValueError(f"unknown currency {token!r}")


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

    Scale words are case-insensitive: thousand/thousands/k, million/millions/
    m/mm and billion/billions/b/bn. Currency symbols ``$`` and ``US$`` mean
    USD, and ``C$``, ``USD`` and ``CAD`` mean USD or CAD. A bare number needs
    a currency in ``unit_hint``; a value currency that disagrees with an
    explicit hint currency, a percentage with a currency, or a bare number
    with the generic hint ``"currency"`` is ambiguous and raises
    ``ValueError``.
    """
    text = value.strip()
    if not text:
        raise ValueError("empty amount")
    paren_negative = False
    if text.startswith("(") and text.endswith(")"):
        inner = text[1:-1].strip()
        if not inner:
            raise ValueError(f"cannot parse amount {value!r}")
        paren_negative = True
        text = inner
    match = _VALUE_RE.fullmatch(text)
    if match is None:
        raise ValueError(f"cannot parse amount {value!r}")

    signs = [sign for sign in (match.group("sign1"), match.group("sign2")) if sign]
    if len(signs) > 1:
        raise ValueError(f"ambiguous sign in amount {value!r}")
    sign_negative = bool(signs) and signs[0] in ("-", _MINUS_SIGN)

    tokens = [token for token in (match.group("cur1"), match.group("cur2")) if token]
    currencies = {_currency_token(token) for token in tokens}
    if len(currencies) > 1:
        raise ValueError(f"ambiguous currency in amount {value!r}")
    explicit_currency = next(iter(currencies), None)
    explicit_percent = match.group("pct") is not None
    if explicit_percent and explicit_currency is not None:
        raise ValueError(f"amount {value!r} is both a percentage and a currency")

    try:
        magnitude = Decimal(match.group("number").replace(",", ""))
    except InvalidOperation as error:  # pragma: no cover - regex rejects this first
        raise ValueError(f"cannot parse amount {value!r}") from error
    amount_dec = magnitude * _scale_factor(scale)
    if paren_negative or sign_negative:
        amount_dec = -amount_dec
    amount = float(amount_dec)

    kind, hint_currency, hint_per_share = _parse_unit_hint(unit_hint)
    if explicit_percent:
        if hint_currency is not None:
            raise ValueError(
                f"ambiguous unit: percentage {value!r} with currency hint {unit_hint!r}"
            )
        return (amount, "percent", None)
    if kind == "percent":
        if explicit_currency is not None:
            raise ValueError(
                f"ambiguous unit: currency amount {value!r} with percent hint {unit_hint!r}"
            )
        return (amount, "percent", None)
    if (
        explicit_currency is not None
        and hint_currency is not None
        and explicit_currency != hint_currency
    ):
        raise ValueError(
            f"ambiguous currency: value says {explicit_currency}, unit hint says {hint_currency}"
        )
    currency = explicit_currency or hint_currency
    if currency is None:
        raise ValueError(f"ambiguous currency for amount {value!r} with hint {unit_hint!r}")
    unit = f"{currency}/shares" if hint_per_share else currency
    return (amount, unit, currency)


def _fiscal_position(document_date: date, fiscal_year_end_month: int) -> tuple[int, int]:
    """Return ``(fiscal_year, fiscal_quarter)`` of ``document_date``.

    The fiscal year is numbered by the calendar year in which it ends and its
    first month is the month after ``fiscal_year_end_month``; quarters are
    three-month blocks from that first month (months only, because the issuer
    metadata carries no fiscal year-end day).
    """
    fiscal_year = (
        document_date.year
        if document_date.month <= fiscal_year_end_month
        else document_date.year + 1
    )
    start_month = fiscal_year_end_month % 12 + 1
    quarter = ((document_date.month - start_month) % 12) // 3 + 1
    return (fiscal_year, quarter)


def _year_from_token(token: str) -> int:
    """Expand a two-digit fiscal year (``27`` -> 2027) or parse four digits."""
    year = int(token)
    return 2000 + year if len(token) == 2 else year


def _explicit_year(text: str) -> int | None:
    """Return the first explicit fiscal year in ``text``, if any."""
    match = _FY_TOKEN_RE.search(text)
    if match:
        return _year_from_token(match.group(1))
    match = _FISCAL_YEAR_RE.search(text)
    if match:
        return int(match.group(1))
    match = _STANDALONE_YEAR_RE.search(text)
    return int(match.group(0)) if match else None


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

    A fiscal year ends in ``fiscal_year_end_month``; the fiscal year containing
    ``document_date`` ends in ``document_date.year`` when the document's month
    is at or before the end month, otherwise the next year. Its first quarter
    starts the month after the end month and each quarter spans three months.
    Yearless quarter wording (``"the fourth quarter"``) uses the fiscal year
    containing ``document_date``; ``"next quarter"``, ``"this quarter"`` and
    ``"last quarter"`` advance or step back one quarter in that calendar, and
    ``"next year"``/``"this year"`` step the fiscal year. Half-year wording
    (``"the second half"``, ``"H1"``, ``"half-year"``) and unrecognised text
    return ``None``. ``"fiscal 2027"``, ``"fiscal year 2027"``, ``"full year
    2026"`` and ``"FY27"`` return full years; ``"Q1 fiscal 2027"``, ``"the
    fourth quarter of 2026"`` and ``"the fourth quarter"`` return quarters.
    """
    if not isinstance(fiscal_year_end_month, int) or not 1 <= fiscal_year_end_month <= 12:
        raise ValueError(f"fiscal_year_end_month must be in 1..12, got {fiscal_year_end_month!r}")
    if not text or not text.strip():
        return None
    wording = text.strip()
    if _HALF_RE.search(wording):
        return None
    current_fy, current_quarter = _fiscal_position(document_date, fiscal_year_end_month)

    quarter_number: int | None = None
    match = _QUARTER_NUMBER_RE.search(wording)
    if match:
        quarter_number = int(match.group(1))
    else:
        match = _QUARTER_ORDINAL_RE.search(wording)
        if match:
            quarter_number = _ORDINAL_QUARTERS[match.group(1).lower()]
    if quarter_number is not None:
        year = _explicit_year(wording)
        return PeriodRef(
            period_type="Q",
            fiscal_year=current_fy if year is None else year,
            fiscal_quarter=quarter_number,
        )

    if _NEXT_QUARTER_RE.search(wording):
        if current_quarter == 4:
            return PeriodRef(period_type="Q", fiscal_year=current_fy + 1, fiscal_quarter=1)
        return PeriodRef(
            period_type="Q", fiscal_year=current_fy, fiscal_quarter=current_quarter + 1
        )
    if _CURRENT_QUARTER_RE.search(wording):
        return PeriodRef(period_type="Q", fiscal_year=current_fy, fiscal_quarter=current_quarter)
    if _PREVIOUS_QUARTER_RE.search(wording):
        if current_quarter == 1:
            return PeriodRef(period_type="Q", fiscal_year=current_fy - 1, fiscal_quarter=4)
        return PeriodRef(
            period_type="Q", fiscal_year=current_fy, fiscal_quarter=current_quarter - 1
        )

    match = _FY_TOKEN_RE.search(wording)
    if match:
        return PeriodRef(period_type="FY", fiscal_year=_year_from_token(match.group(1)))
    match = _FISCAL_YEAR_RE.search(wording)
    if match:
        return PeriodRef(period_type="FY", fiscal_year=int(match.group(1)))
    match = _FULL_YEAR_RE.search(wording)
    if match:
        year = int(match.group(1)) if match.group(1) else current_fy
        return PeriodRef(period_type="FY", fiscal_year=year)
    if _NEXT_YEAR_RE.search(wording):
        return PeriodRef(period_type="FY", fiscal_year=current_fy + 1)
    if _CURRENT_YEAR_RE.search(wording):
        return PeriodRef(period_type="FY", fiscal_year=current_fy)
    return None


def _label_tokens(label: str) -> tuple[list[str], bool, bool]:
    """Return ``(tokens, non_gaap_marker, gaap_marker)`` for a metric label."""
    raw = label.strip().lower()
    non_gaap = bool(re.search(r"\bnon[-\s]*gaap\b", raw)) or "nongaap" in raw
    adjusted = bool(re.search(r"\badjusted\b", raw))
    gaap = bool(re.search(r"\bgaap\b", raw)) and not non_gaap
    tokens: list[str] = []
    raw_tokens = re.findall(r"[a-z0-9]+", raw)
    index = 0
    while index < len(raw_tokens):
        token = raw_tokens[index]
        if token == "non" and index + 1 < len(raw_tokens) and raw_tokens[index + 1] == "gaap":
            index += 2
            continue
        if token in ("gaap", "adjusted", "nongaap"):
            index += 1
            continue
        if token in _STOP_WORDS:
            index += 1
            continue
        tokens.append(token)
        index += 1
    return (tokens, non_gaap or adjusted, gaap)


def _is_eps_label(tokens: list[str]) -> bool:
    if "eps" in tokens:
        return True
    return "per" in tokens and "share" in tokens and ("earnings" in tokens or "income" in tokens)


def normalize_metric(label: str) -> tuple[str, str]:
    """Map a document metric label to ``(metric, basis)``.

    ``label`` is the document's own wording (for example ``"net sales"``,
    ``"adjusted EPS"``, ``"GAAP diluted EPS"``, ``"gross margin"`` or
    ``"capital expenditures"``). Returns the A-45 ``metric`` enum value
    (``revenue``, ``eps_diluted``, ``eps_adjusted``, ``gross_margin``,
    ``operating_margin``, ``operating_income``, ``net_income``,
    ``ebitda_adjusted``, ``capex``, ``free_cash_flow`` or ``other``) and the
    ``basis`` (``gaap``, ``non_gaap`` or ``unspecified``) using the documented
    synonym table in the module docstring. Matching ignores case, punctuation
    and filler words; a label with ``adjusted`` or a non-GAAP marker takes
    ``non_gaap`` (and an EPS label becomes ``eps_adjusted``), an explicit
    ``GAAP`` marker takes ``gaap`` for an EPS label, and an unrecognised label
    returns ``("other", "unspecified")``. Raises nothing; an empty or unknown
    label is ``other`` with basis ``unspecified``.
    """
    tokens, non_gaap_marker, gaap_marker = _label_tokens(label)
    if not tokens:
        return ("other", "unspecified")
    if _is_eps_label(tokens):
        if non_gaap_marker:
            return ("eps_adjusted", "non_gaap")
        if gaap_marker:
            return ("eps_diluted", "gaap")
        return ("eps_diluted", "gaap")
    alias = _METRIC_ALIASES.get(tuple(tokens))
    if alias is None:
        return ("other", "unspecified")
    metric, default_basis = alias
    if non_gaap_marker:
        basis = "non_gaap"
    elif gaap_marker:
        basis = "gaap"
    else:
        basis = default_basis
    return (metric, basis)
