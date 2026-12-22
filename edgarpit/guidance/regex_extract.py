"""Deterministic regex baseline for forward guidance (decision A-47).

The regex extractor reads the same cleaned ``EX-99.1`` text as the LLM path and
uses the same normaliser, so both sources produce rows valid under
``GuidanceSchema`` with the same units and fiscal-period rules. It makes no
network or provider calls and is deterministic: the same text always yields the
same frame.

The baseline recognises these guidance shapes in prose:

- an expectation verb (``expects``/``anticipates``/``projects``/``forecasts``/
  ``guides``/``sees``) followed by a metric and ``to be``/``of``/``in the range
  of``/``between`` and an amount or range, optionally with ``approximately``,
  ``at least`` or ``up to`` before the amount;
- ``<metric> guidance of`` (``at``/``in the range of``/``between``) an amount;
- ``<metric> is expected to grow`` a percentage or range;
- passive ``<metric> is expected to be`` an amount or range;
- tab-separated table rows while an ``Outlook``/``Guidance`` heading is active
  (metric cells and value cells flattened as tab lines).

False-positive guards skip a sentence or table row when it refers to analysts
or consensus, or reports historical results (``reported``, ``was``/``were``,
past-tense movement verbs). The evidence of a row is always the matched
sentence or tab line itself, verbatim and capped at 500 characters.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import polars as pl

from edgarpit.guidance.llm_extract import DocContext
from edgarpit.guidance.normalize import (
    PeriodRef,
    normalize_amount,
    normalize_metric,
    parse_period,
)
from edgarpit.schemas import GuidanceSchema

REGEX_VERSION = "regex-v4"

_MINUS = "\u2212"
_DASHES = "\u2013\u2014"
_CURRENCY = r"(?:US\$|C\$|\$|USD\b|CAD\b)"
_SCALE = r"(?:thousands?|millions?|billions?|bn|mm|[kmb])"
_FILLER = (
    r"(?:between|from|in\s+the\s+range\s+of|in\s+a\s+range\s+of|a\s+range\s+of|range\s+of|"
    r"ranging\s+from|to\s+be|of|at)"
)
_QUALIFIER = (
    r"(?:no\s+less\s+than|not\s+less\s+than|no\s+more\s+than|not\s+more\s+than|"
    r"at\s+least|at\s+most|greater\s+than|more\s+than|less\s+than|up\s+to|"
    r"minimum\s+of|maximum\s+of|approximately|about|around|roughly|nearly)"
)
_QUALIFIER_RE = re.compile(rf"\b(?P<q>{_QUALIFIER})\b", re.IGNORECASE)
_LEADING_QUALIFIER_RE = re.compile(rf"^\s*(?P<q>{_QUALIFIER})\b\s*", re.IGNORECASE)
_LEADING_FILLER_RE = re.compile(rf"^\s*(?P<filler>{_FILLER})\b\s*", re.IGNORECASE)
_RANGE_SEPARATOR_RE = re.compile(
    rf"\s*(?:\bto\b|\band\b|\bthrough\b|[-{_DASHES}])\s*", re.IGNORECASE
)
_PLUS_MINUS_RE = re.compile(r"\s*,?\s*(?:\+/-|\+-|plus\s+or\s+minus|\+\s*or\s*-)\s*", re.IGNORECASE)
_DIRECTION_RE = re.compile(
    r"^(?:a\s+|an\s+|the\s+)?"
    r"(?P<dir>down|decline[sd]?|decrease[sd]?|drop[sd]?|fall(?:s|ing)?|"
    r"up|increase[sd]?|rise|rises|grow(?:th|ing)?)\b(?:\s+of)?\s*",
    re.IGNORECASE,
)
_NEGATIVE_DIRECTIONS = frozenset(
    {
        "down",
        "decline",
        "declines",
        "declined",
        "decrease",
        "decreases",
        "decreased",
        "drop",
        "drops",
        "dropped",
        "fall",
        "falls",
        "falling",
    }
)
_BULLET_RE = re.compile(r"^\s*(?:[•▪◦]|[-*](?=\s))\s*")
_AMOUNT_TOKEN_RE = re.compile(
    rf"""
    (?<![A-Za-z0-9])
    (?P<open>\(\s*)?
    (?P<sign1>[-{_MINUS}])?\s*
    (?P<cur1>{_CURRENCY})?\s*
    (?P<sign2>[-{_MINUS}])?\s*
    (?P<number>(?:\d{{1,3}}(?:,\d{{3}})+|\d+|\.\d+)(?:\.\d+)?)
    (?:\s*(?P<close>\)))?
    (?:\s*(?P<pct>%|percent\b))?
    (?:\s*(?P<scale>{_SCALE}))?
    (?:\s*(?P<cur2>{_CURRENCY}))?
    (?![A-Za-z0-9])
    """,
    re.IGNORECASE | re.VERBOSE,
)

_VERB_RE = re.compile(
    r"\b(?:expects?|expecting|anticipates?|anticipating|projects?|projecting|"
    r"forecasts?|forecasting|guides?|guiding|sees?|seeing|plans?|planning|"
    r"targets?|targeting|estimates?|estimating)\b",
    re.IGNORECASE,
)
_CONNECTOR_RE = re.compile(r"\b(?:in\s+the\s+range\s+of|to\s+be|between|of)\b", re.IGNORECASE)
_VERBLESS_CONNECTOR_RE = re.compile(
    r"\b(?:in\s+the\s+range\s+of|to\s+be|between|of|at|is|are)\b", re.IGNORECASE
)
_GUIDANCE_WORD_RE = re.compile(r"\bguidance\b", re.IGNORECASE)
_GROWTH_RE = re.compile(
    r"(?P<metric>[A-Za-z][^.;:!?]{0,120}?)\s+(?:is|are)\s+"
    r"(?:expected|anticipated|projected|forecast(?:ed)?|estimated)\s+to\s+"
    r"(?:grow|increase|rise)(?:\s+by)?\s+(?P<rest>.+)",
    re.IGNORECASE,
)
_PASSIVE_RE = re.compile(
    r"(?P<metric>[A-Za-z][^.;:!?]{0,120}?)\s+(?:is|are)?\s*"
    r"(?:expected|anticipated|projected|forecast(?:ed)?|estimated)\s+"
    r"(?:to\s+be|to\s+range\s+from|to\s+come\s+in\s+(?:at|between)|at)\s+"
    r"(?P<rest>.+)",
    re.IGNORECASE,
)
_ANALYST_RE = re.compile(
    r"\b(?:analysts?|analyst\s+estimates?|consensus|street(?:\s+estimates?)?|"
    r"refinitiv|bloomberg|factset|reuters|zacks)\b",
    re.IGNORECASE,
)
_PAST_RE = re.compile(
    r"\b(?:totaled|totalled|increased|decreased|declined|grew|rose|fell|dropped)\b",
    re.IGNORECASE,
)
_PAST_BE_RE = re.compile(r"\b(?:was|were)\b", re.IGNORECASE)
_PAST_REPORT_RE = re.compile(r"\b(?:reported|posted|recorded)\b", re.IGNORECASE)
_EXPLICIT_FULL_YEAR_RE = re.compile(
    r"\b(?:full[-\s]?year|full\s+fiscal\s+year)\s+((?:19|20)\d{2})\b",
    re.IGNORECASE,
)
_TRAILING_PASSIVE_RE = re.compile(
    r"(?P<metric>[A-Za-z][^.;:!?]{0,100}?)\s+"
    r"(?P<connector>in\s+the\s+range\s+of|in\s+a\s+range\s+of|between|of|at|to\s+be)\s+"
    r"(?P<rest>.+?)\s+(?:is|are)\s+"
    r"(?:expected|anticipated|projected|forecast(?:ed)?|estimated)\b",
    re.IGNORECASE,
)
_FORWARD_CUE_RE = re.compile(
    r"\b(?:guidance|outlook|expects?|expecting|expected|anticipates?|anticipating|anticipated|"
    r"projects?|projecting|projected|forecasts?|forecasting|forecasted|guides?|guiding|"
    r"sees?|seeing|targets?|targeted|plans?|planning|will|estimates?|estimated|should)\b",
    re.IGNORECASE,
)
_BOILERPLATE_RE = re.compile(
    r"\b(?:forward-looking\s+statements?|cautionary\s+note|actual\s+results\s+may\s+differ|"
    r"undue\s+reliance)\b",
    re.IGNORECASE,
)
_HALF_RE = re.compile(
    r"\b(?:first|second|1st|2nd)[-\s]+half\b|\bhalf[-\s]?year\b|\bh[12]\b", re.IGNORECASE
)
_YEAR_IN_CONTEXT_RE = re.compile(
    r"\b(?:in|for|during|of|from|through|outlook|fiscal|year)\s+((?:19|20)\d{2})\b"
    r"|\b((?:19|20)\d{2})\s+(?:\w+\s+){0,3}(?:outlook|guidance|targets?|plans?)\b",
    re.IGNORECASE,
)
_FISCAL_YEAR_ENDING_RE = re.compile(
    r"\b(?:fiscal\s+year|year)\s+ending\s+"
    r"(?:[A-Za-z]+\s+\d{1,2},?\s*)?((?:19|20)\d{2})\b",
    re.IGNORECASE,
)
_LEADING_YEAR_RE = re.compile(r"^\s*((?:19|20)\d{2})\b")
_LEADING_QUARTER_RE = re.compile(
    r"^\s*(?:Q\s*([1-4])|([1-4])\s*Q)\s*(?:FY\s*)?['\u2019]?((?:19|20)?\d{2})\b",
    re.IGNORECASE,
)
_COMPARISON_RE = re.compile(
    r"\b(?:compared\s+(?:to|with)|compares?\s+(?:to|with)|versus|vs\.?|"
    r"prior[- ]year|a\s+year\s+ago|last\s+year)\b",
    re.IGNORECASE,
)
_BASIS_CONTEXT_RE = re.compile(
    r"\bon\s+an?\s+(adjusted|non[-\s]?gaap|gaap|reported)\s+basis\b",
    re.IGNORECASE,
)
_LEADING_PERIOD_PREFIX_RE = re.compile(
    r"^(?:(?:the|its|our|a|an)\s+)?"
    r"(?:(?:full[-\s]?year|fiscal(?:\s+year)?|fy)\s*\d{2,4}|"
    r"q[1-4](?:\s+(?:fiscal\s+)?\d{2,4})?|"
    r"(?:first|second|third|fourth)\s+quarter(?:\s+of\s+(?:fiscal\s+)?\d{2,4})?)\b\s*",
    re.IGNORECASE,
)
_BARE_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_WORD_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9&/'\-.()]*")
_FOOTNOTE_DIGITS_RE = re.compile(r"(?<=[A-Za-z])\d+(?:,\d+)*")
_FOOTNOTE_PARENS_RE = re.compile(r"\(\s*\d+(?:\s*,\s*\d+)*\s*\)")
_FOOTNOTE_MARKS_RE = re.compile(r"[*†‡]+")
_SCALE_CONTEXT_RE = re.compile(
    r"\b(?:in|amounts?\s+in|\$\s+in)\s+(thousands?|millions?|billions?)\b",
    re.IGNORECASE,
)
_UNITS_NOTE_RE = re.compile(
    r"^\s*\(?\s*(?:\$\s*)?(?:in\s+)?(thousands?|millions?|billions?)"
    r"(?:\s+of\s+dollars?)?\s*\)?\s*$",
    re.IGNORECASE,
)
_GUIDANCE_CUE_RE = re.compile(
    r"\b(?:guidance|outlook|expects?|expecting|expected|anticipates?|anticipating|anticipated|"
    r"projects?|projecting|projected|forecasts?|forecasting|forecasted|guides?|guiding|sees?|"
    r"seeing|targets?|targeted|plans?|planning|estimates?|estimated)\b",
    re.IGNORECASE,
)
_LEADING_WORDS = frozenset(
    {
        "fiscal",
        "year",
        "fy",
        "full-year",
        "full",
        "quarter",
        "quarters",
        "q1",
        "q2",
        "q3",
        "q4",
        "first",
        "second",
        "third",
        "fourth",
        "1st",
        "2nd",
        "3rd",
        "4th",
        "for",
        "the",
        "a",
        "an",
        "its",
        "our",
        "their",
        "this",
        "that",
        "these",
        "those",
        "and",
        "or",
        "also",
        "now",
        "currently",
        "still",
        "reported",
        "consolidated",
        "expected",
        "estimated",
        "updated",
        "revised",
        "prior",
        "previous",
        "original",
        "approximately",
        "about",
    }
)
_TRIM_PUNCTUATION = " \t\r\n,;:-"


@dataclass(frozen=True)
class _MetricInfo:
    metric_text: str
    metric: str
    basis: str


@dataclass(frozen=True)
class _Candidate:
    metric: _MetricInfo
    period: PeriodRef
    low: float | None
    high: float | None
    qualifier: str
    unit: str
    currency: str | None
    evidence: str


@dataclass(frozen=True)
class _Unit:
    text: str
    is_table: bool


_GUIDANCE_SCHEMA: dict[str, Any] = {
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


def _strip_bullet(text: str) -> str:
    """Remove a leading bullet marker while keeping the rest of the line."""
    return _BULLET_RE.sub("", text, count=1).strip()


def _iter_units(text: str) -> list[_Unit]:
    """Split text into prose sentences and tab-flattened table lines in order."""
    units: list[_Unit] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if "\t" in raw_line and _BULLET_RE.match(raw_line) is None:
            units.append(_Unit(text=raw_line.strip(), is_table=True))
            continue
        for part in re.split(r"(?<=[.!?])\s+", stripped):
            sentence = part.strip()
            if sentence:
                units.append(_Unit(text=sentence, is_table=False))
    return units


def _qualifier_kind(phrase: str) -> str:
    normal = " ".join(phrase.lower().split())
    if normal in {
        "no less than",
        "not less than",
        "at least",
        "greater than",
        "more than",
        "minimum of",
    }:
        return "at_least"
    if normal in {
        "no more than",
        "not more than",
        "at most",
        "less than",
        "up to",
        "maximum of",
    }:
        return "at_most"
    return "approximately"


def _currency_code(token: str) -> str | None:
    upper = token.upper()
    if upper in ("$", "US$", "USD"):
        return "USD"
    if upper in ("C$", "CAD"):
        return "CAD"
    return None


def _detect_currency(text: str) -> str | None:
    """Return USD/CAD when exactly one currency is mentioned in ``text``."""
    has_cad = bool(re.search(r"C\$|\bCAD\b", text, re.IGNORECASE))
    has_usd = bool(re.search(r"US\$|\bUSD\b|(?<![A-Za-z])\$", text, re.IGNORECASE))
    if has_cad and has_usd:
        return None
    if has_cad:
        return "CAD"
    if has_usd:
        return "USD"
    return None


def _detect_scale(text: str) -> str | None:
    match = _SCALE_CONTEXT_RE.search(text)
    return match.group(1).lower() if match else None


def _is_guarded(text: str) -> bool:
    """True for analyst/consensus, historical or boilerplate sentences."""
    if _ANALYST_RE.search(text) or _BOILERPLATE_RE.search(text):
        return True
    if _PAST_BE_RE.search(text):
        return True
    has_forward_cue = bool(_FORWARD_CUE_RE.search(text))
    if _PAST_RE.search(text) and not has_forward_cue:
        return True
    if _COMPARISON_RE.search(text) and not has_forward_cue:
        return True
    return bool(_PAST_REPORT_RE.search(text) and not has_forward_cue)


def _period_from_text(text: str, ctx: DocContext) -> PeriodRef | None:
    """Parse a period from ``text``, also accepting a bare year in context."""
    if _HALF_RE.search(text):
        return None
    period = parse_period(
        text,
        fiscal_year_end_month=ctx.fiscal_year_end_month,
        document_date=ctx.document_date,
    )
    if period is not None:
        if period.period_type == "Q":
            full_year = _EXPLICIT_FULL_YEAR_RE.search(text)
            if full_year is not None:
                return PeriodRef(period_type="FY", fiscal_year=int(full_year.group(1)))
        return period
    ending = _FISCAL_YEAR_ENDING_RE.search(text)
    if ending is not None:
        return parse_period(
            f"fiscal {ending.group(1)}",
            fiscal_year_end_month=ctx.fiscal_year_end_month,
            document_date=ctx.document_date,
        )
    match = _YEAR_IN_CONTEXT_RE.search(text)
    if match is None:
        return None
    year = match.group(1) or match.group(2)
    return parse_period(
        f"fiscal {year}",
        fiscal_year_end_month=ctx.fiscal_year_end_month,
        document_date=ctx.document_date,
    )


def _period_from_table_label(text: str, ctx: DocContext) -> PeriodRef | None:
    """Parse a leading year or quarter-year from a table row or heading."""
    year_match = _LEADING_YEAR_RE.match(text)
    if year_match is not None:
        return parse_period(
            f"fiscal {year_match.group(1)}",
            fiscal_year_end_month=ctx.fiscal_year_end_month,
            document_date=ctx.document_date,
        )
    quarter_match = _LEADING_QUARTER_RE.match(text)
    if quarter_match is not None:
        quarter = int(quarter_match.group(1) or quarter_match.group(2))
        year_text = quarter_match.group(3)
        year = 2000 + int(year_text) if len(year_text) == 2 else int(year_text)
        if 1 <= quarter <= 4:
            return PeriodRef(period_type="Q", fiscal_year=year, fiscal_quarter=quarter)
    return None


def _apply_basis_context(metric: _MetricInfo, sentence: str) -> _MetricInfo:
    """Apply an explicit ``on a ... basis`` phrase to a metric's basis."""
    if re.search(r",\s*or\s+[$C]?\d", sentence, re.IGNORECASE):
        return metric
    markers = {match.group(1).lower() for match in _BASIS_CONTEXT_RE.finditer(sentence)}
    if len(markers) != 1:
        return metric
    marker = next(iter(markers))
    if marker in ("adjusted", "non-gaap", "non gaap", "nongaap"):
        if metric.basis == "non_gaap":
            return metric
        prefix = "adjusted "
    elif marker in ("gaap", "reported"):
        if metric.basis == "gaap":
            return metric
        prefix = "GAAP "
    else:
        return metric
    adjusted_metric, adjusted_basis = normalize_metric(prefix + metric.metric_text)
    if adjusted_metric == "other":
        return metric
    return _MetricInfo(
        metric_text=metric.metric_text,
        metric=adjusted_metric,
        basis=adjusted_basis,
    )


def _clean_metric_candidate(candidate: str) -> str:
    """Strip footnote markers and descriptive words from a label candidate."""
    cleaned = _FOOTNOTE_DIGITS_RE.sub("", candidate)
    cleaned = _FOOTNOTE_PARENS_RE.sub(" ", cleaned)
    cleaned = _FOOTNOTE_MARKS_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(_TRIM_PUNCTUATION)
    cleaned = re.sub(
        r"\s+(?:range|outlook|guidance|estimates?|view)\s*$", "", cleaned, flags=re.IGNORECASE
    )
    return cleaned.strip(_TRIM_PUNCTUATION)


def _normalized_suffix(fragment: str, start: int, tokens: list[re.Match[str]]) -> str:
    """Return the cleaned label of ``tokens[start:]`` within ``fragment``."""
    return _clean_metric_candidate(fragment[tokens[start].start() : tokens[-1].end()])


def _is_leading_token(token: str) -> bool:
    """Whether a token may precede a metric label (period, determiner, year)."""
    lower = token.lower()
    if lower in _LEADING_WORDS or lower.isdigit():
        return True
    return bool(re.fullmatch(r"(?:fy|[1-4]q|q[1-4])['\u2019]?\d{2,4}", lower))


def _extract_metric_label(
    fragment: str, *, allow_other: bool = False, strict_prefix: bool = False
) -> _MetricInfo | None:
    """Return the longest recognised metric suffix of a label fragment."""
    tokens = list(_WORD_TOKEN_RE.finditer(fragment))
    fallback: _MetricInfo | None = None
    for start in range(len(tokens)):
        if strict_prefix and start > 0:
            previous = tokens[start - 1].group(0)
            if not _is_leading_token(previous):
                break
        first = tokens[start].group(0).lower()
        if first in _LEADING_WORDS or first.isdigit():
            continue
        if len(tokens) - start > 12:
            continue
        candidate = _normalized_suffix(fragment, start, tokens)
        if not candidate:
            continue
        candidate = re.sub(r"\s*\([A-Za-z0-9]{1,3}\)$", "", candidate).strip()
        variants = [candidate]
        if candidate.lower().startswith("total "):
            variants.append(candidate[6:].strip())
        for variant in variants:
            metric, basis = normalize_metric(variant)
            if metric != "other":
                return _MetricInfo(metric_text=variant, metric=metric, basis=basis)
            if allow_other and fallback is None:
                fallback = _MetricInfo(metric_text=variant, metric=metric, basis=basis)
    return fallback


def _normalize_token(
    match: re.Match[str],
    *,
    metric: str,
    shared_currency: str | None,
    shared_scale: str | None,
    percent: bool,
) -> tuple[float, str, str | None] | None:
    """Normalise one matched amount token into ``(amount, unit, currency)``."""
    open_paren = match.group("open")
    close_paren = match.group("close")
    if bool(open_paren) != bool(close_paren):
        return None
    if percent:
        scale = None
        hint = "percent"
    else:
        scale = match.group("scale") or shared_scale
        if shared_currency is None:
            return None
        hint = (
            f"{shared_currency}/shares"
            if metric in ("eps_diluted", "eps_adjusted")
            else shared_currency
        )
    negative = bool(open_paren) or any(
        sign in ("-", _MINUS)
        for sign in (match.group("sign1"), match.group("sign2"))
        if sign is not None
    )
    sign = "-" if negative else ""
    raw_number = match.group("number")
    value_text = f"{sign}{raw_number}%" if percent else f"{sign}{raw_number}"
    try:
        return normalize_amount(value_text, scale, hint)
    except ValueError:
        return None


def _parse_value_expression(
    value_text: str,
    *,
    metric: str,
    sentence: str,
    fallback_scale: str | None = None,
    fallback_currency: str | None = None,
    force_percent: bool = False,
) -> tuple[float | None, float | None, str, str, str | None] | None:
    """Parse an amount, range and qualifier; return the A-45 value fields."""
    working = value_text.lstrip(" \t,;")
    if not working:
        return None
    qualifier_kind: str | None = None
    negative_direction = False
    while True:
        match = _LEADING_QUALIFIER_RE.match(working)
        if match is not None:
            if qualifier_kind is None:
                qualifier_kind = _qualifier_kind(match.group("q"))
            working = working[match.end() :]
            continue
        match = _LEADING_FILLER_RE.match(working)
        if match is not None:
            working = working[match.end() :]
            continue
        match = _DIRECTION_RE.match(working)
        if match is not None:
            if match.group("dir").lower() in _NEGATIVE_DIRECTIONS:
                negative_direction = True
            working = working[match.end() :]
            continue
        break
    if not working:
        return None
    first = _AMOUNT_TOKEN_RE.match(working)
    if first is None:
        return None
    leftover = working[first.end() :]
    second: re.Match[str] | None = None
    plus_minus = False
    separator = _PLUS_MINUS_RE.match(leftover)
    if separator is not None:
        after = leftover[separator.end() :]
        candidate_second = _AMOUNT_TOKEN_RE.match(after)
        if candidate_second is not None:
            second = candidate_second
            plus_minus = True
    if second is None:
        separator = _RANGE_SEPARATOR_RE.match(leftover)
        if separator is not None:
            after = leftover[separator.end() :]
            while True:
                match = _LEADING_QUALIFIER_RE.match(after)
                if match is not None:
                    after = after[match.end() :]
                    continue
                match = _LEADING_FILLER_RE.match(after)
                if match is not None:
                    after = after[match.end() :]
                    continue
                break
            candidate_second = _AMOUNT_TOKEN_RE.match(after)
            if candidate_second is not None:
                second = candidate_second
    tokens = [first] if second is None else [first, second]

    currencies: list[str] = []
    for token in tokens:
        for group in ("cur1", "cur2"):
            raw_currency = token.group(group)
            if raw_currency is not None:
                code = _currency_code(raw_currency)
                if code is not None and code not in currencies:
                    currencies.append(code)
    if len(currencies) > 1:
        return None
    explicit_currency = currencies[0] if currencies else None
    has_percent_token = any(token.group("pct") is not None for token in tokens)
    has_currency_marker = bool(re.search(r"C\$|US\$|\$|\bUSD\b|\bCAD\b", value_text, re.I))
    percent = has_percent_token or (force_percent and not has_currency_marker)
    if percent and explicit_currency is not None:
        return None
    if percent:
        shared_currency = None
    else:
        shared_currency = explicit_currency or fallback_currency or _detect_currency(sentence)
    if percent:
        shared_scale = None
    else:
        token_scales = [token.group("scale") for token in tokens if token.group("scale")]
        shared_scale = token_scales[0] if token_scales else fallback_scale
    if metric in ("eps_diluted", "eps_adjusted") and not percent:
        fallback_scale = None
        shared_scale = next(
            (token.group("scale") for token in tokens if token.group("scale")), None
        )

    bounds: list[tuple[float, str, str | None]] = []
    for token in tokens:
        token_currency_raw = token.group("cur1") or token.group("cur2")
        token_currency = (
            _currency_code(token_currency_raw) if token_currency_raw is not None else None
        )
        if (
            token_currency is not None
            and shared_currency is not None
            and token_currency != shared_currency
        ):
            return None
        if not percent and shared_currency is None:
            return None
        bound = _normalize_token(
            token,
            metric=metric,
            shared_currency=shared_currency,
            shared_scale=shared_scale,
            percent=percent,
        )
        if bound is None:
            return None
        bounds.append(bound)

    if second is not None:
        first_amount, unit_low, currency_low = bounds[0]
        second_amount, unit_high, currency_high = bounds[1]
        if (unit_low, currency_low) != (unit_high, currency_high):
            return None
        if plus_minus:
            return (
                first_amount - second_amount,
                first_amount + second_amount,
                "range",
                unit_low,
                currency_low,
            )
        low, high = first_amount, second_amount
        if negative_direction:
            low, high = -low, -high
        if low > high:
            low, high = high, low
        return (low, high, "range", unit_low, currency_low)

    amount, unit, currency = bounds[0]
    if negative_direction:
        amount = -amount
    if qualifier_kind is None:
        qualifier_match = _QUALIFIER_RE.search(value_text)
        if qualifier_match is not None:
            qualifier_kind = _qualifier_kind(qualifier_match.group("q"))
    if qualifier_kind == "at_least":
        return (amount, None, "at_least", unit, currency)
    if qualifier_kind == "at_most":
        return (None, amount, "at_most", unit, currency)
    if qualifier_kind == "approximately":
        return (amount, amount, "approximately", unit, currency)
    return (amount, amount, "point", unit, currency)


def _candidate_from_parts(
    metric: _MetricInfo,
    period: PeriodRef,
    parsed: tuple[float | None, float | None, str, str, str | None],
    evidence: str,
) -> _Candidate:
    low, high, qualifier, unit, currency = parsed
    adjusted_metric = _apply_basis_context(metric, evidence)
    return _Candidate(
        metric=adjusted_metric,
        period=period,
        low=low,
        high=high,
        qualifier=qualifier,
        unit=unit,
        currency=currency,
        evidence=evidence[:500],
    )


def _plausible_verbless_prefix(prefix: str) -> bool:
    """Whether text before a verbless connector looks like a metric label."""
    text = prefix.strip()
    if not text:
        return False
    if len(_WORD_TOKEN_RE.findall(text)) > 10:
        return False
    return not re.search(r"[$%]|\b\d{2,}\b", text)


_GUIDANCE_LINK_RE = re.compile(
    r"^\s*(?:is|are|was|were|has|have|had|been|now|will\s+be|to\s+be|expected\s+to\s+be|"
    r"remains?|stays?|increased|raised|lowered|reduced|cut|updated|revised|reaffirmed|"
    r"maintained|narrowed|at|of|between|in\s+the\s+range\s+of|in\s+a\s+range\s+of|"
    r"range\s+of|for)\b\s*",
    re.IGNORECASE,
)


def _guidance_clause(
    parse_text: str,
    *,
    metric_allow_other: bool,
    sentence: str,
) -> tuple[_MetricInfo, tuple[float | None, float | None, str, str, str | None]] | None:
    """Extract a ``guidance`` clause with the metric before or after the word."""
    for word in _GUIDANCE_WORD_RE.finditer(parse_text):
        left = parse_text[: word.start()]
        left_tokens = _WORD_TOKEN_RE.findall(left)
        metric = None
        if len(left_tokens) <= 10 and not re.search(r"[$%]", left):
            metric = _extract_metric_label(left, allow_other=metric_allow_other)
        if metric is not None:
            right = parse_text[word.end() :]
            while True:
                match = _GUIDANCE_LINK_RE.match(right)
                if match is None:
                    match = _LEADING_PERIOD_PREFIX_RE.match(right)
                if match is None:
                    break
                right = right[match.end() :]
            parsed = _parse_value_expression(right, metric=metric.metric, sentence=sentence)
            if parsed is not None:
                return (metric, parsed)
        right_after = parse_text[word.end() :]
        for_match = re.match(r"\s*(?:for|on)\s+(?P<rest>.+)", right_after, re.IGNORECASE)
        if for_match is None:
            continue
        fragment = for_match.group("rest")
        connector = _CONNECTOR_RE.search(fragment)
        if connector is None:
            continue
        metric = _extract_metric_label(
            fragment[: connector.start()], allow_other=metric_allow_other
        )
        if metric is None:
            continue
        parsed = _parse_value_expression(
            fragment[connector.end() :], metric=metric.metric, sentence=sentence
        )
        if parsed is not None:
            return (metric, parsed)
    return None


def _extract_prose(
    sentence: str,
    ctx: DocContext,
    *,
    fallback_period: PeriodRef | None = None,
    allow_verbless: bool = False,
    allow_other: bool = False,
) -> _Candidate | None:
    """Match the prose guidance shapes in one sentence."""
    parse_text = _strip_bullet(sentence)
    if not parse_text or _is_guarded(parse_text):
        return None
    period = _period_from_text(parse_text, ctx) or fallback_period
    if period is None:
        return None

    for verb in _VERB_RE.finditer(parse_text):
        clause = parse_text[verb.end() :]
        connector = _CONNECTOR_RE.search(clause)
        if connector is None:
            continue
        metric = _extract_metric_label(clause[: connector.start()], allow_other=allow_other)
        if metric is None:
            continue
        parsed = _parse_value_expression(
            clause[connector.end() :], metric=metric.metric, sentence=parse_text
        )
        if parsed is not None:
            return _candidate_from_parts(metric, period, parsed, sentence)

    guided = _guidance_clause(parse_text, metric_allow_other=allow_other, sentence=parse_text)
    if guided is not None:
        return _candidate_from_parts(guided[0], period, guided[1], sentence)

    growth_match = _GROWTH_RE.search(parse_text)
    if growth_match is not None:
        metric = _extract_metric_label(growth_match.group("metric"), allow_other=allow_other)
        if metric is not None:
            parsed = _parse_value_expression(
                growth_match.group("rest"),
                metric=metric.metric,
                sentence=parse_text,
                force_percent=True,
            )
            if parsed is not None:
                return _candidate_from_parts(metric, period, parsed, sentence)

    passive_match = _PASSIVE_RE.search(parse_text)
    if passive_match is not None:
        metric = _extract_metric_label(passive_match.group("metric"), allow_other=allow_other)
        if metric is not None:
            parsed = _parse_value_expression(
                passive_match.group("rest"), metric=metric.metric, sentence=parse_text
            )
            if parsed is not None:
                return _candidate_from_parts(metric, period, parsed, sentence)

    trailing_match = _TRAILING_PASSIVE_RE.search(parse_text)
    if trailing_match is not None:
        metric = _extract_metric_label(trailing_match.group("metric"), allow_other=allow_other)
        if metric is not None:
            parsed = _parse_value_expression(
                trailing_match.group("rest"), metric=metric.metric, sentence=parse_text
            )
            if parsed is not None:
                return _candidate_from_parts(metric, period, parsed, sentence)

    if allow_verbless and not _COMPARISON_RE.search(parse_text):
        for connector in _VERBLESS_CONNECTOR_RE.finditer(parse_text):
            prefix = parse_text[: connector.start()]
            if not _plausible_verbless_prefix(prefix):
                continue
            metric = _extract_metric_label(prefix, allow_other=allow_other)
            if metric is None:
                continue
            parsed = _parse_value_expression(
                parse_text[connector.end() :],
                metric=metric.metric,
                sentence=parse_text,
            )
            if parsed is not None:
                return _candidate_from_parts(metric, period, parsed, sentence)
    return None


def _single_amount_count(cell: str) -> int:
    return sum(1 for _ in _AMOUNT_TOKEN_RE.finditer(cell))


def _has_range_separator(cell: str) -> bool:
    return _RANGE_SEPARATOR_RE.search(cell) is not None


def _is_period_only_cell(cell: str, ctx: DocContext) -> bool:
    if re.search(r"[$%]|\b(?:USD|CAD|US\$|C\$|thousand|million|billion|bn|mm)\b", cell, re.I):
        return False
    return _period_from_text(cell, ctx) is not None


def _extract_table_candidate(
    line: str,
    period: PeriodRef,
    ctx: DocContext,
    *,
    fallback_scale: str | None,
    fallback_currency: str | None,
    allow_other: bool = True,
    non_gaap_context: bool = False,
) -> _Candidate | None:
    """Match one tab-flattened Outlook/Guidance table row."""
    if _is_guarded(line):
        return None
    cells = [cell.replace("\u200b", "").strip() for cell in line.split("\t")]
    metric: _MetricInfo | None = None
    metric_index: int | None = None
    for index, cell in enumerate(cells):
        if not cell:
            continue
        stripped_label = re.sub(
            r"(?i)\s+(?:outlook|guidance|estimates?|view)\b.*$", "", cell
        ).strip()
        info = _extract_metric_label(stripped_label, allow_other=allow_other, strict_prefix=True)
        if info is not None:
            metric = info
            metric_index = index
            break
    if metric is None or metric_index is None:
        return None
    if (
        non_gaap_context
        and metric.metric == "eps_diluted"
        and "gaap" not in metric.metric_text.lower()
    ):
        converted, converted_basis = normalize_metric(f"non-GAAP {metric.metric_text}")
        if converted != "other":
            metric = _MetricInfo(
                metric_text=metric.metric_text,
                metric=converted,
                basis=converted_basis,
            )
    value_parts: list[str] = []
    for index, cell in enumerate(cells):
        if index == metric_index or not cell:
            continue
        if _is_period_only_cell(cell, ctx):
            continue
        if not re.search(r"\d|\$|%", cell) and _QUALIFIER_RE.search(cell) is None:
            continue
        value_parts.append(cell)
    if not value_parts:
        return None
    if len(value_parts) == 2 and all(
        _single_amount_count(part) == 1 and not _has_range_separator(part) for part in value_parts
    ):
        value_text = f"{value_parts[0]} to {value_parts[1]}"
    else:
        value_text = " ".join(value_parts)
    parsed = _parse_value_expression(
        value_text,
        metric=metric.metric,
        sentence=line,
        fallback_scale=fallback_scale,
        fallback_currency=fallback_currency,
    )
    if parsed is None:
        return None
    return _candidate_from_parts(metric, period, parsed, line)


def _extract_candidates(text: str, ctx: DocContext) -> list[_Candidate]:
    """Scan prose and table-shaped guidance rows in document order."""
    candidates: list[_Candidate] = []
    guidance_active = False
    table_active = False
    table_non_gaap = False
    context_period: PeriodRef | None = None
    context_scale: str | None = None
    context_currency: str | None = None
    for unit in _iter_units(text):
        if unit.is_table:
            lower = unit.text.lower()
            has_outlook_word = "outlook" in lower or "guidance" in lower
            line_period = _period_from_text(unit.text, ctx)
            if line_period is None and has_outlook_word and _BARE_YEAR_RE.search(unit.text):
                year_match = _BARE_YEAR_RE.search(unit.text)
                if year_match is not None:
                    line_period = parse_period(
                        f"fiscal {year_match.group(0)}",
                        fiscal_year_end_month=ctx.fiscal_year_end_month,
                        document_date=ctx.document_date,
                    )
            if has_outlook_word:
                table_active = True
            if line_period is None:
                line_period = _period_from_table_label(unit.text, ctx)
            if line_period is not None and table_active:
                context_period = line_period
            line_scale = _detect_scale(unit.text)
            if line_scale is not None and table_active:
                context_scale = line_scale
            line_currency = _detect_currency(unit.text)
            if line_currency is not None and table_active:
                context_currency = line_currency
            if not table_active:
                continue
            period = line_period or context_period
            if period is None:
                continue
            candidate = _extract_table_candidate(
                unit.text,
                period,
                ctx,
                fallback_scale=context_scale,
                fallback_currency=context_currency,
                non_gaap_context=table_non_gaap,
            )
            if candidate is not None:
                candidates.append(candidate)
            continue

        parse_text = _strip_bullet(unit.text)
        if not parse_text:
            continue
        is_bullet = unit.text != parse_text
        units_note = _UNITS_NOTE_RE.match(parse_text)
        line_period = _period_from_text(parse_text, ctx)
        lower_parse = parse_text.lower()
        has_outlook_word = "outlook" in lower_parse or "guidance" in lower_parse
        has_cue = bool(_GUIDANCE_CUE_RE.search(parse_text))
        lead_in = parse_text.rstrip().endswith(":")
        heading_like = len(parse_text) <= 100 and not parse_text.rstrip().endswith((".", "!", "?"))
        table_active = has_outlook_word or (
            table_active and (units_note is not None or (heading_like and line_period is not None))
        )
        guidance_active = has_cue or (
            guidance_active and (is_bullet or lead_in or (heading_like and line_period is not None))
        )
        if line_period is not None and (guidance_active or not _is_guarded(parse_text)):
            explicit_quarter = bool(
                re.search(
                    r"\bquarter\b|\bq[1-4]\s*(?:fiscal\s+)?(?:fy\s*)?(?:\d{4}|\d{2})\b",
                    parse_text,
                    re.IGNORECASE,
                )
            )
            if line_period.period_type == "Q" and not explicit_quarter:
                pass
            else:
                context_period = line_period
        if has_outlook_word or units_note is not None:
            line_scale = _detect_scale(parse_text)
            if line_scale is not None:
                context_scale = line_scale
            line_currency = _detect_currency(parse_text)
            if line_currency is not None:
                context_currency = line_currency
        if has_outlook_word and re.search(r"\bnon[-\s]?gaap\b", parse_text, re.IGNORECASE):
            table_non_gaap = True
        bullet_guidance = is_bullet and guidance_active
        candidate = _extract_prose(
            unit.text,
            ctx,
            fallback_period=context_period if guidance_active else None,
            allow_verbless=bullet_guidance,
            allow_other=bullet_guidance,
        )
        if candidate is not None:
            candidates.append(candidate)
    return candidates


def _row_values(candidate: _Candidate, ctx: DocContext, item_no: int) -> tuple[object, ...]:
    return (
        ctx.cik,
        ctx.accession,
        ctx.document,
        ctx.acceptance_ts,
        ctx.ts_imputed,
        "regex",
        REGEX_VERSION,
        item_no,
        candidate.metric.metric,
        candidate.metric.metric_text,
        candidate.metric.basis,
        candidate.period.period_type,
        candidate.period.fiscal_year,
        candidate.period.fiscal_quarter,
        candidate.low,
        candidate.high,
        candidate.qualifier,
        candidate.unit,
        candidate.currency,
        candidate.evidence,
    )


def extract_regex(text: str, ctx: DocContext) -> pl.DataFrame:
    """Extract guidance items from one press release with pattern rules.

    ``text`` is the cleaned ``EX-99.1`` document text and ``ctx`` the filing
    metadata (CIK, accession, document, acceptance time and imputed flag,
    fiscal year-end month and document date) copied into the rows. Returns a
    Polars frame valid under ``GuidanceSchema`` with ``source='regex'``,
    ``extractor_version=REGEX_VERSION`` and ``item_no`` numbered 1..n in
    document order; every row's ``evidence`` is the matched sentence, a
    verbatim substring of ``text`` of at most 500 characters. The result is
    deterministic. Raises no exception for text without guidance; an input
    with no matches returns an empty frame with the contract columns and
    dtypes.
    """
    candidates = _extract_candidates(text, ctx)
    kept = [
        candidate for candidate in candidates if candidate.evidence and candidate.evidence in text
    ]
    rows = [_row_values(candidate, ctx, item_no) for item_no, candidate in enumerate(kept, start=1)]
    frame = pl.DataFrame(rows, schema=_GUIDANCE_SCHEMA, orient="row")
    GuidanceSchema.validate(frame)
    return frame
