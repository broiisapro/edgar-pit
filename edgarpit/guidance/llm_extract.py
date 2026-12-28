"""LLM guidance extractor: versioned prompt, parsing and evidence guard (decision A-47).

``build_messages`` turns cleaned press-release text into the chat messages for
the current prompt version, ``parse_response`` turns the assistant's JSON reply
into ``raw.guidance`` rows after strict validation and normalisation, and
``extract_llm`` makes the one provider call per document. Items whose evidence
is not found in the source text are dropped and counted, never kept.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import polars as pl

from edgarpit.guidance.normalize import PeriodRef, normalize_amount, normalize_metric, parse_period
from edgarpit.llm.provider import LLMProvider, Message
from edgarpit.schemas import (
    GUIDANCE_BASES,
    GUIDANCE_COLUMNS,
    GUIDANCE_METRICS,
    GUIDANCE_QUALIFIERS,
    GuidanceSchema,
)

PROMPT_VERSION = "prompt-v4"

#: Instruction and JSON-schema template directory; the active version is
#: ``prompts/<PROMPT_VERSION>.md``.
PROMPTS_DIR = Path(__file__).with_name("prompts")

#: Maximum number of characters of selected document text sent in the user
#: message (about 4 000 input tokens together with the system template).
TEXT_CHAR_BUDGET = 16000

#: Output-token cap requested from the provider for one document extraction.
#: An endpoint may spend part of this budget on internal reasoning before
#: emitting the JSON body, so the cap is far above the size of the longest
#: item list; very long earnings releases with large guidance tables needed
#: more than 32,768 tokens without reaching the stop reason.
MAX_OUTPUT_TOKENS = 65536

_GUIDANCE_DTYPES: dict[str, Any] = {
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

# Sentence boundaries split on terminal punctuation followed by whitespace or
# on line breaks, which keeps flattened table rows separate.
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_GUIDANCE_WORDS_RE = re.compile(
    r"\b(?:outlook|guidance|expects?|expected|expecting|anticipates?|anticipated|"
    r"anticipating|forecasts?|forecasted|forecasting|projects?|projected|projecting|"
    r"ranges?|ranging|sees|targets?|targeting|guides?)\b",
    re.IGNORECASE,
)
_NUMBER_RE = re.compile(r"\d")
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)
_SCALE_RE = re.compile(
    r"(?<![A-Za-z])(thousands?|millions?|billions?|bn|mm|[kmb])(?![A-Za-z])",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")

_EPS_METRICS = frozenset({"eps_diluted", "eps_adjusted"})
_POINT_QUALIFIERS = frozenset({"point", "approximately"})
_MONTH_NUMBERS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}
_COMPACT_QUARTER_RE = re.compile(
    r"^(?:q\s*([1-4])|([1-4])\s*q)\s*['\u2019]?(\d{2}|\d{4})$",
    re.IGNORECASE,
)
_MONTH_DATE = (
    r"(?P<month>" + "|".join(_MONTH_NUMBERS) + r")\s+"
    r"(?:(?P<day>\d{1,2}),?\s+)?(?P<year>(?:19|20)\d{2})"
)
_FISCAL_ENDING_RE = re.compile(
    rf"^(?:the\s+)?(?:full\s+)?fiscal(?:\s+year)?\s+(?:ending|ended)\s+{_MONTH_DATE}$",
    re.IGNORECASE,
)
_QUARTER_ENDING_RE = re.compile(
    r"^(?:the\s+)?(?:fiscal\s+)?(?:quarter|three\s+months|three-month\s+period)\s+"
    rf"(?:ending|ended)\s+{_MONTH_DATE}$",
    re.IGNORECASE,
)
_MONTH_QUARTER_RE = re.compile(rf"^(?:the\s+)?{_MONTH_DATE}\s+quarter$", re.IGNORECASE)
#: A 52/53-week period can end in the first days of the month after its nominal
#: month end (a June quarter ending July 1), so such dates count as that month.
_WEEK_CALENDAR_SPILL_DAYS = 7
_BARE_DOLLAR_RE = re.compile(r"(?<![A-Za-z])\$")
_BARE_YEAR_RE = re.compile(r"^((?:19|20)\d{2})$")
_PLAN_YEAR_RE = re.compile(
    r"^((?:19|20)\d{2})\s+(?:operating\s+plan|plan|outlook|guidance|budget)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DocContext:
    """The filing metadata a document's guidance rows inherit.

    ``cik`` is the issuer's zero-padded CIK, ``accession`` and ``document`` the
    filing's accession and the ``EX-99.1`` file name (for example
    ``a8kexhibit991.htm``), ``acceptance_ts`` the filing's UTC acceptance time
    and ``ts_imputed`` its imputed flag (copied from ``raw.filings``, the only
    thing that decides when guidance is known). ``fiscal_year_end_month`` is the
    issuer's fiscal year-end month (1-12) and ``document_date`` the date the
    document was published (the acceptance date in New York), both used to
    resolve fiscal periods and relative wording.
    """

    cik: str
    accession: str
    document: str
    acceptance_ts: datetime
    ts_imputed: bool
    fiscal_year_end_month: int
    document_date: date


@dataclass(frozen=True)
class ExtractStats:
    """Counts from parsing one document's LLM response.

    ``items`` is the number of kept guidance rows, ``dropped_no_evidence`` the
    number of parsed items dropped because their evidence did not occur in the
    document text, and ``dropped_invalid`` the number dropped for a schema or
    normalisation failure.
    """

    items: int = 0
    dropped_no_evidence: int = 0
    dropped_invalid: int = 0


class _InvalidItem(ValueError):
    """One candidate item failed schema or normalisation validation."""


@dataclass(frozen=True)
class _ParsedItem:
    """A validated and normalised item before the evidence guard."""

    metric: str
    metric_text: str
    basis: str
    period_type: str
    fiscal_year: int
    fiscal_quarter: int | None
    low: float | None
    high: float | None
    qualifier: str
    unit: str
    currency: str | None
    evidence: str


def _prompt_template() -> str:
    """Return the text of the active prompt template."""
    return (PROMPTS_DIR / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")


def _is_guidance_sentence(sentence: str) -> bool:
    """True when ``sentence`` has a guidance keyword and a numeric figure."""
    return bool(_GUIDANCE_WORDS_RE.search(sentence)) and bool(_NUMBER_RE.search(sentence))


def _select_text(text: str, *, budget: int = TEXT_CHAR_BUDGET) -> str:
    """Select document passages for the user message within ``budget`` chars.

    Sentences are split on terminal punctuation followed by whitespace and on
    line breaks. Sentences containing a guidance keyword (outlook, guidance,
    expects, anticipates, forecast, range, projects, sees, targets, guides and
    inflections) together with a digit are placed first in document order, then
    all remaining sentences in document order. Sentences are appended with a
    newline separator while they fit the character budget; a first sentence
    longer than the budget is truncated, later ones that do not fit are skipped.
    """
    if not text or not text.strip():
        return ""
    sentences = [
        sentence.strip() for sentence in _SENTENCE_SPLIT_RE.split(text) if sentence.strip()
    ]
    priority = [sentence for sentence in sentences if _is_guidance_sentence(sentence)]
    ordinary = [sentence for sentence in sentences if not _is_guidance_sentence(sentence)]
    selected: list[str] = []
    used = 0
    for sentence in [*priority, *ordinary]:
        separator = "\n" if selected else ""
        extra = len(separator) + len(sentence)
        if used + extra <= budget:
            selected.append(sentence)
            used += extra
        elif not selected:
            selected.append(sentence[:budget])
            used = len(selected[0])
    return "\n".join(selected)


def build_messages(text: str) -> list[Message]:
    """Build the chat messages for one document's cleaned ``EX-99.1`` text.

    ``text`` is the cleaned press-release text as stored in ``raw.filings_text``.
    Returns the system message (the :data:`PROMPT_VERSION` instructions and JSON output
    schema) followed by one user message carrying the selected text passages,
    guidance-bearing sentences first and the rest after, capped at
    :data:`TEXT_CHAR_BUDGET` (16 000) characters.
    """
    return [
        Message(role="system", content=_prompt_template()),
        Message(role="user", content=_select_text(text)),
    ]


def _strip_fence(content: str) -> str:
    """Return the JSON text from ``content``, unwrapping a Markdown code fence."""
    text = content.strip()
    match = _FENCE_RE.search(text)
    if match is not None:
        return match.group(1).strip()
    return text


def _load_items(content: str) -> list[object]:
    """Parse the assistant reply and return its raw item list.

    Accepts a JSON object with an ``items`` array (optionally in a code fence)
    or a top-level JSON array. Raises :class:`ValueError` for malformed JSON or
    an unsupported top-level shape.
    """
    if not isinstance(content, str):
        raise ValueError("LLM response content must be text")
    text = _strip_fence(content)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as error:
        raise ValueError("LLM response is not valid JSON") from error
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        items = payload.get("items")
        if isinstance(items, list):
            return items
        raise ValueError("LLM response JSON object must contain an items list")
    raise ValueError("LLM response JSON must be an object with items or a list")


def _split_scale(raw: str) -> tuple[str, str | None]:
    """Split a written amount into its number text and an optional scale word."""
    matches = list(_SCALE_RE.finditer(raw))
    if not matches:
        return (raw, None)
    if len(matches) > 1:
        raise ValueError(f"ambiguous scale words in amount {raw!r}")
    match = matches[0]
    cleaned = (raw[: match.start()] + " " + raw[match.end() :]).strip()
    return (cleaned, match.group(1).lower())


def _unit_hint(raw_unit: object, amount_text: str) -> tuple[str, bool]:
    """Return ``(hint, force_per_share)`` for ``normalize_amount``.

    Missing units are inferred from a percent sign or the currency symbol in
    ``amount_text``. Common per-share spellings are mapped to the normaliser's
    ``USD/shares``/``CAD/shares`` hints; a bare "per share" hint infers the
    currency from the amount and marks the result as per-share.
    """
    if raw_unit is None or (isinstance(raw_unit, str) and not raw_unit.strip()):
        if "%" in amount_text or "percent" in amount_text.lower():
            return ("percent", False)
        return ("currency", False)
    if not isinstance(raw_unit, str):
        raise ValueError("unit must be text")
    key = " ".join(raw_unit.strip().lower().split())
    if key in ("percent", "percentage", "%"):
        return ("percent", False)
    if "share" in key:
        if "usd" in key or "$" in key:
            return ("USD/shares", False)
        if "cad" in key or "c$" in key:
            return ("CAD/shares", False)
        return ("currency", True)
    if key in ("usd", "us$", "$"):
        return ("USD", False)
    if key in ("cad", "c$"):
        return ("CAD", False)
    return (raw_unit.strip(), False)


def _normalize_bound(
    raw: object, raw_unit: object, metric: str
) -> tuple[float, str, str | None] | None:
    """Normalise one low/high value to ``(amount, unit, currency)`` or ``None``."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError("boolean is not an amount")
    if isinstance(raw, (int, float)):
        text = str(raw)
    elif isinstance(raw, str):
        text = raw.strip()
    else:
        raise ValueError("amount must be text, a number or null")
    if not text:
        raise ValueError("empty amount")
    hint, force_per_share = _unit_hint(raw_unit, text)
    cleaned, scale = _split_scale(text)
    if hint in ("CAD", "CAD/shares"):
        # Canadian issuers write their own dollars as a bare "$"; the stated
        # unit decides, while an explicit "US$" still contradicts it.
        cleaned = _BARE_DOLLAR_RE.sub("C$", cleaned)
    amount, unit, currency = normalize_amount(cleaned, scale, hint)
    if force_per_share and unit in ("USD", "CAD"):
        unit = f"{unit}/shares"
    if metric in _EPS_METRICS and unit in ("USD", "CAD"):
        unit = f"{unit}/shares"
    return (amount, unit, currency)


def _period_end_month(match: re.Match[str]) -> tuple[int, int]:
    """Return the ``(year, month)`` a matched period-end date belongs to.

    A date in the first :data:`_WEEK_CALENDAR_SPILL_DAYS` days of a month
    belongs to the previous month (52/53-week calendars).
    """
    month = _MONTH_NUMBERS[match.group("month").lower()]
    year = int(match.group("year"))
    day = match.group("day")
    if day is None or int(day) > _WEEK_CALENDAR_SPILL_DAYS:
        return (year, month)
    return (year, month - 1) if month > 1 else (year - 1, 12)


def _normalize_period_wording(wording: str, ctx: DocContext) -> str:
    """Convert common period spellings into the forms ``parse_period`` accepts.

    Handles compact quarters (``1Q24``, ``Q1'24``), fiscal years ending on a
    date (``fiscal year ending June 30, 2019``), quarters named by their last
    month (``June 2017 quarter``, ``three months ending January 31, 2022``)
    mapped into the issuer's fiscal calendar, bare years (``2024``) and plan
    years (``2019 operating plan``). Each form must cover the whole wording:
    anything longer, such as ``first quarter of the fiscal year ending June 30,
    2019``, a multi-year or half-year period, or a quarter whose last month is
    not a fiscal quarter end, is returned unchanged for ``parse_period`` to
    resolve or reject.
    """
    text = " ".join(wording.split())
    compact = _COMPACT_QUARTER_RE.fullmatch(text)
    if compact is not None:
        compact_quarter = compact.group(1) or compact.group(2)
        year_token = compact.group(3)
        compact_year = int(year_token) if len(year_token) == 4 else 2000 + int(year_token)
        return f"Q{compact_quarter} fiscal {compact_year}"
    ending = _FISCAL_ENDING_RE.fullmatch(text)
    if ending is not None:
        return f"fiscal {_period_end_month(ending)[0]}"
    dated = _QUARTER_ENDING_RE.fullmatch(text) or _MONTH_QUARTER_RE.fullmatch(text)
    if dated is not None:
        year, month = _period_end_month(dated)
        months_into_year = (month - ctx.fiscal_year_end_month - 1) % 12 + 1
        if months_into_year % 3 != 0:
            return text
        fiscal_year = year if month <= ctx.fiscal_year_end_month else year + 1
        return f"Q{months_into_year // 3} fiscal {fiscal_year}"
    year_only = _BARE_YEAR_RE.fullmatch(text) or _PLAN_YEAR_RE.fullmatch(text)
    if year_only is not None:
        return f"fiscal {year_only.group(1)}"
    return text


def _period_from_item(item: Mapping[str, Any], ctx: DocContext) -> PeriodRef:
    """Resolve the item's period wording or structured period fields."""
    wording = item.get("period")
    if wording is None:
        for alias in ("period_text", "period_wording", "fiscal_period"):
            if item.get(alias) is not None:
                wording = item.get(alias)
                break
    if wording is not None:
        if not isinstance(wording, str):
            raise _InvalidItem("period must be text")
        normalized = _normalize_period_wording(wording, ctx)
        reference = parse_period(
            normalized,
            fiscal_year_end_month=ctx.fiscal_year_end_month,
            document_date=ctx.document_date,
        )
        if reference is None:
            raise _InvalidItem(f"unparseable period {wording!r}")
        return reference
    if any(key in item for key in ("period_type", "fiscal_year", "fiscal_quarter")):
        period_type = item.get("period_type")
        fiscal_year = item.get("fiscal_year")
        fiscal_quarter = item.get("fiscal_quarter")
        if not isinstance(period_type, str) or period_type not in ("FY", "Q"):
            raise _InvalidItem("invalid period_type")
        if isinstance(fiscal_year, bool) or not isinstance(fiscal_year, int):
            raise _InvalidItem("invalid fiscal_year")
        if fiscal_quarter is not None and (
            isinstance(fiscal_quarter, bool)
            or not isinstance(fiscal_quarter, int)
            or not 1 <= fiscal_quarter <= 4
        ):
            raise _InvalidItem("invalid fiscal_quarter")
        if period_type == "FY":
            if fiscal_quarter is not None:
                raise _InvalidItem("FY item must have no fiscal_quarter")
            return PeriodRef(period_type="FY", fiscal_year=fiscal_year, fiscal_quarter=None)
        if fiscal_quarter is None:
            raise _InvalidItem("Q item needs a fiscal_quarter")
        return PeriodRef(period_type="Q", fiscal_year=fiscal_year, fiscal_quarter=fiscal_quarter)
    raise _InvalidItem("missing period")


def _parse_item(item: object, ctx: DocContext) -> _ParsedItem:
    """Validate and normalise one raw response item."""
    if not isinstance(item, dict):
        raise _InvalidItem("item is not a JSON object")
    metric = item.get("metric")
    if not isinstance(metric, str) or metric not in GUIDANCE_METRICS:
        raise _InvalidItem("invalid metric enum")
    metric_text = item.get("metric_text")
    if not isinstance(metric_text, str) or not metric_text.strip():
        raise _InvalidItem("invalid metric_text")
    basis_raw = item.get("basis")
    if basis_raw is None:
        _, derived_basis = normalize_metric(metric_text)
        basis = derived_basis if derived_basis in GUIDANCE_BASES else "unspecified"
    elif isinstance(basis_raw, str) and basis_raw in GUIDANCE_BASES:
        basis = basis_raw
    else:
        raise _InvalidItem("invalid basis enum")
    period = _period_from_item(item, ctx)
    qualifier = item.get("qualifier")
    if not isinstance(qualifier, str) or qualifier not in GUIDANCE_QUALIFIERS:
        raise _InvalidItem("invalid qualifier enum")
    raw_unit = item.get("unit")
    raw_low = item.get("low")
    raw_high = item.get("high")
    if raw_low is None and raw_high is None:
        raise _InvalidItem("item has no low or high bound")
    try:
        low_bound = _normalize_bound(raw_low, raw_unit, metric)
        high_bound = _normalize_bound(raw_high, raw_unit, metric)
    except ValueError as error:
        raise _InvalidItem(f"invalid amount: {error}") from error
    if qualifier in _POINT_QUALIFIERS:
        if low_bound is None and high_bound is not None:
            low_bound = high_bound
        elif high_bound is None and low_bound is not None:
            high_bound = low_bound
    bounds = [bound for bound in (low_bound, high_bound) if bound is not None]
    if not bounds:
        raise _InvalidItem("item has no usable bound")
    units = {bound[1] for bound in bounds}
    currencies = {bound[2] for bound in bounds}
    if len(units) != 1 or len(currencies) != 1:
        raise _InvalidItem("low and high disagree on unit or currency")
    unit = next(iter(units))
    currency = next(iter(currencies))
    low = low_bound[0] if low_bound is not None else None
    high = high_bound[0] if high_bound is not None else None
    if low is not None and high is not None and low > high:
        raise _InvalidItem("low is greater than high")
    evidence = item.get("evidence")
    if not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 500:
        raise _InvalidItem("evidence must be a 1-500 character sentence")
    return _ParsedItem(
        metric=metric,
        metric_text=metric_text,
        basis=basis,
        period_type=period.period_type,
        fiscal_year=period.fiscal_year,
        fiscal_quarter=period.fiscal_quarter,
        low=low,
        high=high,
        qualifier=qualifier,
        unit=unit,
        currency=currency,
        evidence=evidence,
    )


def _collapse_ws_with_positions(text: str) -> tuple[str, list[int]]:
    """Collapse whitespace runs to one space and map each output index back."""
    chars: list[str] = []
    positions: list[int] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char.isspace():
            start = index
            while index < length and text[index].isspace():
                index += 1
            chars.append(" ")
            positions.append(start)
        else:
            chars.append(char)
            positions.append(index)
            index += 1
    return ("".join(chars), positions)


def _match_evidence(evidence: str, text: str) -> str | None:
    """Return the verbatim text span matching ``evidence``, or ``None``.

    Comparison ignores whitespace differences (runs of whitespace in both
    strings are treated as a single space, and leading/trailing whitespace is
    ignored). The returned string is sliced from the original ``text`` so a
    kept item's evidence is always a literal substring of the document.
    """
    normalized_evidence = _WHITESPACE_RE.sub(" ", evidence).strip()
    if not normalized_evidence:
        return None
    normalized_text, positions = _collapse_ws_with_positions(text)
    start = normalized_text.find(normalized_evidence)
    if start < 0:
        return None
    end = start + len(normalized_evidence) - 1
    return text[positions[start] : positions[end] + 1]


def _frame(rows: list[tuple[object, ...]]) -> pl.DataFrame:
    """Return a ``raw.guidance`` frame from row tuples in contract order."""
    return pl.DataFrame(rows, schema=_GUIDANCE_DTYPES, orient="row").select(GUIDANCE_COLUMNS)


def parse_response(content: str, text: str, ctx: DocContext) -> tuple[pl.DataFrame, ExtractStats]:
    """Parse one assistant JSON reply into ``raw.guidance`` rows and counts.

    ``content`` is the provider's reply (strict JSON, or a JSON object inside a
    Markdown code fence, with a top-level ``items`` array), ``text`` the cleaned
    document text the reply was produced from and ``ctx`` the filing metadata
    copied into each row. Items are validated against the A-45 JSON schema,
    normalised through :mod:`edgarpit.guidance.normalize` (amounts, units,
    periods and metrics), and an item whose ``evidence`` is not a substring of
    ``text`` ignoring whitespace differences is dropped and counted in
    ``dropped_no_evidence``; schema or normalisation failures are counted in
    ``dropped_invalid``. Kept items are numbered 1..n in document order as
    ``item_no``. Returns a Polars frame valid under ``GuidanceSchema`` with
    ``source='llm'`` and ``extractor_version=PROMPT_VERSION``, and the
    :class:`ExtractStats`. Raises :class:`ValueError` when ``content`` is not
    valid JSON with an item array.
    """
    items = _load_items(content)
    records: list[tuple[object, ...]] = []
    dropped_no_evidence = 0
    dropped_invalid = 0
    for raw_item in items:
        try:
            parsed = _parse_item(raw_item, ctx)
        except _InvalidItem:
            dropped_invalid += 1
            continue
        matched_evidence = _match_evidence(parsed.evidence, text)
        if matched_evidence is None:
            dropped_no_evidence += 1
            continue
        if len(matched_evidence) > 500:
            dropped_invalid += 1
            continue
        records.append(
            (
                ctx.cik,
                ctx.accession,
                ctx.document,
                ctx.acceptance_ts,
                ctx.ts_imputed,
                "llm",
                PROMPT_VERSION,
                len(records) + 1,
                parsed.metric,
                parsed.metric_text,
                parsed.basis,
                parsed.period_type,
                parsed.fiscal_year,
                parsed.fiscal_quarter,
                parsed.low,
                parsed.high,
                parsed.qualifier,
                parsed.unit,
                parsed.currency,
                matched_evidence,
            )
        )
    frame = _frame(records)
    GuidanceSchema.validate(frame)
    return (
        frame,
        ExtractStats(
            items=len(records),
            dropped_no_evidence=dropped_no_evidence,
            dropped_invalid=dropped_invalid,
        ),
    )


def extract_llm(
    text: str, ctx: DocContext, provider: LLMProvider
) -> tuple[pl.DataFrame, ExtractStats]:
    """Extract guidance from one press release through ``provider``.

    ``text`` is the cleaned ``EX-99.1`` document text, ``ctx`` its filing
    metadata and ``provider`` the LLM provider to call. Makes exactly one
    provider call for the document (messages from :func:`build_messages`,
    ``cik=ctx.cik``, ``accession=ctx.accession``,
    ``extractor_version=PROMPT_VERSION``), then returns
    ``parse_response(response.content, text, ctx)``. Provider failures
    (``LLMProviderError``) propagate.
    """
    messages = build_messages(text)
    response = provider.complete(
        messages,
        cik=ctx.cik,
        accession=ctx.accession,
        extractor_version=PROMPT_VERSION,
        max_tokens=MAX_OUTPUT_TOKENS,
    )
    return parse_response(response.content, text, ctx)
