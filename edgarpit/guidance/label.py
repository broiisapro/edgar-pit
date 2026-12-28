"""Interactive reference-set labelling tool (decision A-48).

The labels are a reference set produced by an LLM annotator (a different model
from the extractor under evaluation) and not reviewed by a person.
``run_labeller`` is the body of ``edgarpit label``: it walks the documents of a
sample CSV that have not yet been labelled, shows the highlighted candidate
sentences and numbered text in a pager, records each document's items in the
A-45 content shape immediately and atomically, and resumes from whatever the
gold JSONL already holds. ``check_gold`` is the ``edgarpit label --check``
validation pass.

The gold JSONL has one object per reference document with the identifiers
``accession``, ``document``, ``cik``, ``ticker`` and ``split`` (``dev`` or
``test``), ``has_guidance``, ``items`` (the A-45 content shape without the
extractor bookkeeping columns ``source``, ``extractor_version`` and
``item_no``) and ``notes``. Confirmed documents are rewritten to the gold file
through a temporary file in the same directory, fsync and ``os.replace``, so a
crash never leaves a partial line and never loses an already confirmed
document.
"""

from __future__ import annotations

import contextlib
import csv
import json
import math
import os
import re
import sys
import tempfile
import time
from collections import Counter, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, cast

import click
import typer

from edgarpit.guidance.normalize import (
    normalize_amount,
    normalize_metric,
    parse_period,
)
from edgarpit.schemas import (
    GUIDANCE_BASES,
    GUIDANCE_CURRENCIES,
    GUIDANCE_METRICS,
    GUIDANCE_PERIOD_TYPES,
    GUIDANCE_QUALIFIERS,
    GUIDANCE_UNITS,
)

DEFAULT_DOCS_DIR = Path("tests/fixtures/guidance/docs")
_MINUS = "\u2212"
_RANGE_DASHES = "-\u2013\u2014"
_SPAN_SEPARATORS = "-\u2013:"
_CLOSING_PUNCTUATION = "\"'\u201d\u2019)]"
MAX_EVIDENCE_CHARS = 500
SPLIT_NAMES = ("dev", "test")

ACCESSION_RE = re.compile(r"^\d{10}-\d{2}-\d{6}$")
CIK_RE = re.compile(r"^\d{10}$")
METRIC_CHOICES = tuple(GUIDANCE_METRICS)
BASIS_CHOICES = tuple(GUIDANCE_BASES)
PERIOD_CHOICES = tuple(GUIDANCE_PERIOD_TYPES)
QUALIFIER_CHOICES = tuple(GUIDANCE_QUALIFIERS)
UNIT_CHOICES = tuple(GUIDANCE_UNITS)

ITEM_FIELDS = (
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
)
DOC_REQUIRED_FIELDS = (
    "accession",
    "document",
    "cik",
    "ticker",
    "split",
    "has_guidance",
    "items",
)
DOC_ALLOWED_FIELDS = (*DOC_REQUIRED_FIELDS, "notes")

GUIDANCE_KEYWORD_RE = re.compile(
    r"\b(?:"
    r"guidance|outlook|expects?|expected|anticipates?|anticipated|"
    r"forecasts?|project(?:s|ed|ion|ions)?|targets?|sees|"
    r"reaffirms?|reiterates?|initiates?|raises?|raised|lowers?|lowered|"
    r"full[-\s]?year|fiscal[-\s]?year|"
    r"next\s+(?:fiscal\s+)?(?:year|quarter)|future|"
    r"approximately|at\s+least|at\s+most|up\s+to|range|between"
    r")\b",
    re.IGNORECASE,
)
NUMBER_RE = re.compile(r"\d")
PERIOD_PHRASE_PATTERNS = (
    re.compile(
        r"\b(?:first|second|third|fourth|1st|2nd|3rd|4th)[-\s]+quarter"
        r"(?:\s+(?:of\s+)?(?:fiscal\s+)?(?:\d{4}|FY\s*'?\d{2,4}))?\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bQ[1-4]\b(?:\s+fiscal)?(?:\s+'?\d{2,4})?", re.IGNORECASE),
    re.compile(
        r"\b(?:fiscal\s+year|fiscal|full[-\s]?year|FY)\s*'?\d{2,4}\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:next|this|current)\s+(?:fiscal\s+)?(?:quarter|year)\b",
        re.IGNORECASE,
    ),
)
METRIC_PATTERNS = (
    re.compile(r"\badjusted\s+diluted\s+(?:earnings\s+per\s+share|eps)\b", re.IGNORECASE),
    re.compile(r"\badjusted\s+(?:earnings\s+per\s+share|eps)\b", re.IGNORECASE),
    re.compile(
        r"\bnon[-\s]?gaap\s+(?:diluted\s+)?(?:earnings\s+per\s+share|eps)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bgaap\s+(?:diluted\s+)?(?:earnings\s+per\s+share|eps)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bdiluted\s+(?:earnings\s+per\s+share|eps)\b", re.IGNORECASE),
    re.compile(r"\b(?:earnings\s+per\s+(?:diluted\s+)?share|eps)\b", re.IGNORECASE),
    re.compile(
        r"\bgross\s+(?:profit\s+)?margin(?:\s+(?:percentage|rate|percent))?\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\boperating\s+(?:profit\s+|income\s+)?margin(?:\s+(?:percentage|rate|percent))?\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\boperating\s+income\b|\bincome\s+from\s+operations\b|\boperating\s+profit\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bnet\s+(?:income|earnings|profit)\b", re.IGNORECASE),
    re.compile(r"\badjusted\s+ebitda\b|\bebitda\b", re.IGNORECASE),
    re.compile(
        r"\bcapital\s+expenditures?\b|\bcapital\s+spending\b|\bcapex\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bfree\s+cash\s+flows?\b|\bfcf\b", re.IGNORECASE),
    re.compile(r"\b(?:total\s+)?(?:net\s+)?(?:revenues?|sales)\b", re.IGNORECASE),
)
AMOUNT_RE = re.compile(
    r"(?<![\w])(?:(?P<currency>US\$|C\$|\$)\s*)?"
    rf"(?P<sign>[-{_MINUS}])?\s*"
    r"(?P<number>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"(?P<percent>\s*(?:%|percent\b))?"
    r"(?:\s*(?P<scale>thousands?|millions?|billions?|bn|mm|[kKmMbB])(?![A-Za-z]))?"
    r"(?![0-9A-Za-z])",
    re.IGNORECASE,
)
RANGE_GAP_RE = re.compile(
    rf"\s*(?:to|through|and|or|versus|vs\.?|[{_RANGE_DASHES}])\s*",
    re.IGNORECASE,
)
AT_LEAST_RE = re.compile(
    r"\bat\s+least\b|\bmore\s+than\b|\bminimum\b|\bno\s+less\s+than\b|\bnot\s+less\s+than\b",
    re.IGNORECASE,
)
AT_MOST_RE = re.compile(
    r"\bat\s+most\b|\bup\s+to\b|\bno\s+more\s+than\b|\bnot\s+more\s+than\b|\bmaximum\b|"
    r"\bless\s+than\b",
    re.IGNORECASE,
)
APPROX_RE = re.compile(
    r"\bapproximately\b|\babout\b|\broughly\b|\baround\b|\bcirca\b|\bnear\b|~",
    re.IGNORECASE,
)
RANGE_WORD_RE = re.compile(r"\brange\b|\bbetween\b|\bfrom\b", re.IGNORECASE)

_clock: Callable[[], float] = time.monotonic
_NUMBER_WITH_SCALE_RE = re.compile(
    r"^(?P<number>[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)"
    r"\s*(?P<scale>thousands?|millions?|billions?|bn|mm|[kKmMbB])?$",
    re.IGNORECASE,
)
_SCALE_FACTORS = {
    "thousand": 1e3,
    "thousands": 1e3,
    "k": 1e3,
    "million": 1e6,
    "millions": 1e6,
    "m": 1e6,
    "mm": 1e6,
    "billion": 1e9,
    "billions": 1e9,
    "b": 1e9,
    "bn": 1e9,
}


class _InputClosed(Exception):
    """Raised when standard input ends during a prompt."""


@dataclass(frozen=True)
class SampleRow:
    """One row of ``tests/fixtures/guidance/sample.csv``.

    ``accession`` and ``document`` identify the ``EX-99.1`` document;
    ``cik``, ``ticker``, ``split`` (``dev`` or ``test``),
    ``fiscal_year_end_month`` (1-12) and ``document_date`` (the publication date
    used to resolve fiscal periods) fill the labeller header and the item
    defaults. ``country`` is the optional two-letter country code used as a
    currency fallback when a sentence gives a bare number.
    """

    accession: str
    document: str
    cik: str
    ticker: str
    split: str
    fiscal_year_end_month: int
    document_date: date
    country: str | None = None

    @property
    def key(self) -> tuple[str, str]:
        """Return the ``(accession, document)`` key of the sample row."""
        return (self.accession, self.document)


@dataclass(frozen=True)
class LabelItem:
    """One item in the reference set in the A-45 content shape.

    ``low`` and ``high`` are in whole units or percent points; ``currency`` is
    ``None`` exactly when ``unit`` is ``percent``. ``evidence`` is a verbatim
    substring of the cleaned document text, 1-500 characters.
    """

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

    def to_dict(self) -> dict[str, Any]:
        """Return the item as an ordered ``dict`` in the gold JSON key order."""
        return {
            "metric": self.metric,
            "metric_text": self.metric_text,
            "basis": self.basis,
            "period_type": self.period_type,
            "fiscal_year": self.fiscal_year,
            "fiscal_quarter": self.fiscal_quarter,
            "low": self.low,
            "high": self.high,
            "qualifier": self.qualifier,
            "unit": self.unit,
            "currency": self.currency,
            "evidence": self.evidence,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LabelItem:
        """Build an item from a validated gold JSON object."""
        quarter = data["fiscal_quarter"]
        low = data["low"]
        high = data["high"]
        currency = data["currency"]
        return cls(
            metric=str(data["metric"]),
            metric_text=str(data["metric_text"]),
            basis=str(data["basis"]),
            period_type=str(data["period_type"]),
            fiscal_year=int(data["fiscal_year"]),
            fiscal_quarter=None if quarter is None else int(quarter),
            low=None if low is None else float(low),
            high=None if high is None else float(high),
            qualifier=str(data["qualifier"]),
            unit=str(data["unit"]),
            currency=None if currency is None else str(currency),
            evidence=str(data["evidence"]),
        )


@dataclass(frozen=True)
class LabelDoc:
    """One reference-set document in the A-48 gold JSON shape."""

    accession: str
    document: str
    cik: str
    ticker: str
    split: str
    has_guidance: bool
    items: tuple[LabelItem, ...]
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return the document as an ordered ``dict`` in the gold JSON key order."""
        return {
            "accession": self.accession,
            "document": self.document,
            "cik": self.cik,
            "ticker": self.ticker,
            "split": self.split,
            "has_guidance": self.has_guidance,
            "items": [item.to_dict() for item in self.items],
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LabelDoc:
        """Build a document from a validated gold JSON object."""
        raw_items = cast(list[Any], data["items"])
        notes = data.get("notes", "")
        return cls(
            accession=str(data["accession"]),
            document=str(data["document"]),
            cik=str(data["cik"]),
            ticker=str(data["ticker"]),
            split=str(data["split"]),
            has_guidance=bool(data["has_guidance"]),
            items=tuple(LabelItem.from_dict(cast(Mapping[str, Any], item)) for item in raw_items),
            notes=str(notes),
        )


@dataclass(frozen=True)
class Candidate:
    """One guidance candidate sentence of a cleaned document.

    ``number`` is its 1-based number in document order, ``start`` and ``end``
    are character offsets into the full cleaned text (``text[start:end]`` is
    ``text``) and ``text`` is the verbatim sentence of at most 500 characters.
    """

    number: int
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class _RawAmount:
    start: int
    end: int
    currency: str | None
    sign: str | None
    number: str
    percent: str | None
    scale: str | None


@dataclass
class _Draft:
    items: list[LabelItem]
    notes: str = ""
    dirty: bool = False


class _GoldStore:
    """In-memory ordered gold documents keyed by ``(accession, document)``."""

    def __init__(self, docs: Sequence[LabelDoc] = ()) -> None:
        self._docs: dict[tuple[str, str], LabelDoc] = {}
        self._order: list[tuple[str, str]] = []
        for doc in docs:
            key = (doc.accession, doc.document)
            if key in self._docs:
                raise ValueError(f"duplicate gold document {doc.accession} / {doc.document}")
            self._docs[key] = doc
            self._order.append(key)

    def __contains__(self, key: tuple[str, str]) -> bool:
        return key in self._docs

    def get(self, key: tuple[str, str]) -> LabelDoc | None:
        """Return the labelled document for ``key``, or ``None``."""
        return self._docs.get(key)

    def upsert(self, doc: LabelDoc) -> None:
        """Insert ``doc`` or replace its existing entry in place."""
        key = (doc.accession, doc.document)
        if key not in self._docs:
            self._order.append(key)
        self._docs[key] = doc

    def docs(self) -> list[LabelDoc]:
        """Return all documents in gold file order."""
        return [self._docs[key] for key in self._order]

    def remove(self, key: tuple[str, str]) -> None:
        """Remove ``key`` from the store when present."""
        if key in self._docs:
            del self._docs[key]
            self._order.remove(key)


def load_sample(path: Path) -> list[SampleRow]:
    """Read the sample CSV at ``path`` in file order.

    Required columns are ``accession``, ``document``, ``cik``, ``ticker``,
    ``split`` (``dev`` or ``test``), ``fiscal_year_end_month`` (1-12) and
    ``document_date`` (``YYYY-MM-DD``); ``country`` is optional. Returns the
    rows as :class:`SampleRow` values. Raises ``OSError`` when the file cannot
    be read and ``ValueError`` for missing columns or malformed values.
    """
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise ValueError(f"sample CSV {path} has no header")
        required = {
            "accession",
            "document",
            "cik",
            "ticker",
            "split",
            "fiscal_year_end_month",
            "document_date",
        }
        missing = sorted(required - set(reader.fieldnames))
        if missing:
            raise ValueError(f"sample CSV {path} is missing columns: {', '.join(missing)}")
        rows: list[SampleRow] = []
        for line_no, raw in enumerate(reader, start=2):
            accession = (raw.get("accession") or "").strip()
            document = (raw.get("document") or "").strip()
            cik = (raw.get("cik") or "").strip()
            ticker = (raw.get("ticker") or "").strip()
            split = (raw.get("split") or "").strip()
            if not accession or not document or not cik or not ticker:
                raise ValueError(f"sample CSV line {line_no}: empty identifier")
            if split not in SPLIT_NAMES:
                raise ValueError(f"sample CSV line {line_no}: bad split {split!r}")
            try:
                fiscal_month = int(raw["fiscal_year_end_month"])
            except (TypeError, ValueError) as error:
                raise ValueError(f"sample CSV line {line_no}: bad fiscal_year_end_month") from error
            if not 1 <= fiscal_month <= 12:
                raise ValueError(f"sample CSV line {line_no}: fiscal_year_end_month must be 1..12")
            try:
                document_date = date.fromisoformat((raw.get("document_date") or "").strip())
            except ValueError as error:
                raise ValueError(f"sample CSV line {line_no}: bad document_date") from error
            country_value = (raw.get("country") or "").strip()
            rows.append(
                SampleRow(
                    accession=accession,
                    document=document,
                    cik=cik,
                    ticker=ticker,
                    split=split,
                    fiscal_year_end_month=fiscal_month,
                    document_date=document_date,
                    country=country_value or None,
                )
            )
    return rows


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    """Return trimmed ``(start, end)`` spans of sentences of ``text``."""
    spans: list[tuple[int, int]] = []
    length = len(text)
    index = 0
    while index < length:
        while index < length and text[index].isspace():
            index += 1
        if index >= length:
            break
        start = index
        cursor = index
        while cursor < length:
            char = text[cursor]
            if char in ".!?":
                after = cursor + 1
                while after < length and text[after] in _CLOSING_PUNCTUATION:
                    after += 1
                if after == length or text[after].isspace():
                    cursor = after
                    break
            if char == "\n":
                after = cursor + 1
                if after < length and text[after] == "\n":
                    cursor = after + 1
                    break
            cursor += 1
        end = cursor
        while end > start and text[end - 1].isspace():
            end -= 1
        if end > start:
            spans.append((start, end))
        index = max(cursor, index + 1)
    return spans


def _bounded_spans(text: str, start: int, end: int) -> list[tuple[int, int]]:
    """Split ``(start, end)`` into trimmed spans of at most 500 characters."""
    spans: list[tuple[int, int]] = []
    position = start
    while end - position > MAX_EVIDENCE_CHARS:
        cut = position + MAX_EVIDENCE_CHARS
        while cut > position and not text[cut].isspace():
            cut -= 1
        if cut == position:
            cut = position + MAX_EVIDENCE_CHARS
        chunk_end = cut
        while chunk_end > position and text[chunk_end - 1].isspace():
            chunk_end -= 1
        if chunk_end > position:
            spans.append((position, chunk_end))
        position = cut
        while position < end and text[position].isspace():
            position += 1
    while end > position and text[end - 1].isspace():
        end -= 1
    if end > position:
        spans.append((position, end))
    return spans


def find_candidates(text: str) -> list[Candidate]:
    """Return the guidance candidate sentences of ``text`` in document order.

    Sentences are split on sentence punctuation followed by whitespace, on
    paragraph breaks and at at most 500 characters on whitespace boundaries;
    each candidate is a verbatim substring of ``text``. A sentence is a
    candidate when it contains a guidance keyword (for example ``expects``,
    ``guidance``, ``outlook``, ``forecast``, ``range``, ``approximately`` or
    ``at least``) and at least one digit. ``number`` is 1-based in document
    order; ``start``/``end`` are offsets into ``text``.
    """
    candidates: list[Candidate] = []
    for start, end in _sentence_spans(text):
        for piece_start, piece_end in _bounded_spans(text, start, end):
            sentence = text[piece_start:piece_end]
            if GUIDANCE_KEYWORD_RE.search(sentence) and NUMBER_RE.search(sentence):
                candidates.append(
                    Candidate(
                        number=len(candidates) + 1,
                        start=piece_start,
                        end=piece_end,
                        text=sentence,
                    )
                )
    return candidates


def _highlight_text(text: str, candidates: Sequence[Candidate], *, color: bool) -> str:
    """Wrap candidate spans in ANSI highlighting when ``color`` is true."""
    if not color or not candidates:
        return text
    parts: list[str] = []
    position = 0
    for candidate in sorted(candidates, key=lambda item: item.start):
        if candidate.start < position:
            continue
        parts.append(text[position : candidate.start])
        parts.append("\x1b[1;33m")
        parts.append(text[candidate.start : candidate.end])
        parts.append("\x1b[0m")
        position = candidate.end
    parts.append(text[position:])
    return "".join(parts)


def _format_duration(seconds: float | None) -> str:
    """Format a duration in seconds as ``--``, ``35s`` or ``2m05s``."""
    if seconds is None:
        return "--"
    whole = max(0, round(seconds))
    if whole < 60:
        return f"{whole}s"
    return f"{whole // 60}m{whole % 60:02d}s"


def render_page(
    row: SampleRow,
    text: str,
    candidates: Sequence[Candidate],
    *,
    index: int,
    total: int,
    split_done: Mapping[str, int],
    split_total: Mapping[str, int],
    last_duration: float | None,
    avg_duration: float | None,
    color: bool,
) -> str:
    """Render the pager page for one document.

    ``row`` is the sample row, ``text`` the cleaned document text,
    ``candidates`` the result of :func:`find_candidates`, ``index``/``total``
    the 1-based sample position and sample size, ``split_done``/``split_total``
    the labelled counts per split, and ``last_duration``/``avg_duration`` the
    seconds spent on the previous and average confirmed document (``None``
    when there are none). ``color`` enables ANSI highlighting of candidate
    sentences in the numbered text. Returns the page text: header with ticker,
    date, split and time per document, then numbered candidate sentences, then
    the full text with numbered lines.
    """
    lines = [
        f"=== Document {index}/{total}: {row.ticker} | {row.document_date.isoformat()} "
        f"| split {row.split} ===",
        "Progress: "
        + " | ".join(
            f"{name} {split_done.get(name, 0)}/{split_total.get(name, 0)}" for name in SPLIT_NAMES
        )
        + f" | time/doc: last {_format_duration(last_duration)}"
        + f", avg {_format_duration(avg_duration)}",
        f"File: {row.accession} / {row.document}",
        "",
        f"Candidate sentences ({len(candidates)}):",
    ]
    if candidates:
        for candidate in candidates:
            snippet = " ".join(candidate.text.split())
            lines.append(f"  {candidate.number:>2}. {snippet}")
    else:
        lines.append("  (none found; choose a line range from the text below)")
    lines.append("")
    lines.append("Text:")
    highlighted = _highlight_text(text, candidates, color=color)
    text_lines = highlighted.split("\n")
    width = len(str(len(text_lines)))
    for line_no, line in enumerate(text_lines, start=1):
        lines.append(f"{line_no:>{width}} | {line}")
    return "\n".join(lines)


def resolve_evidence(
    selection: str,
    text: str,
    candidates: Sequence[Candidate],
    *,
    default_evidence: str | None = None,
) -> str | None:
    """Resolve an evidence prompt answer to a verbatim substring of ``text``.

    ``selection`` is a candidate number (``3``, ``c3`` or ``#3``), a line
    number (``l12`` or ``line 12``), a 1-based inclusive line range
    (``12-14`` or ``line 12-14``) or empty to accept ``default_evidence`` or
    candidate 1. Returns ``None`` when the answer asks to cancel (``c`` or
    ``cancel``). Raises ``ValueError`` when the answer is malformed, out of
    range, longer than 500 characters or not a substring of ``text``.
    """
    raw = selection.strip()
    if not raw:
        if default_evidence is not None:
            if default_evidence in text and 1 <= len(default_evidence) <= MAX_EVIDENCE_CHARS:
                return default_evidence
            raise ValueError("existing evidence is not a valid substring of the document")
        if candidates:
            return candidates[0].text
        raise ValueError("enter a candidate number or a line range")
    lowered = raw.lower()
    if lowered in ("c", "cancel"):
        return None

    lines = text.split("\n")

    def line_evidence(first: int, last: int) -> str:
        if first < 1 or last > len(lines) or first > last:
            raise ValueError(f"line range {first}-{last} is outside 1-{len(lines)}")
        evidence = "\n".join(lines[first - 1 : last])
        if not evidence:
            raise ValueError("the selected line range is empty")
        if len(evidence) > MAX_EVIDENCE_CHARS:
            raise ValueError(
                f"evidence is {len(evidence)} characters; the limit is {MAX_EVIDENCE_CHARS}"
            )
        if evidence not in text:
            raise ValueError("line selection is not a verbatim substring of the document")
        return evidence

    line_prefix = re.fullmatch(r"(?:line|lines|l)\s*(.+)", lowered)
    if line_prefix is not None:
        rest = line_prefix.group(1).strip()
        single = re.fullmatch(r"(\d+)", rest)
        if single is not None:
            number = int(single.group(1))
            return line_evidence(number, number)
        span = re.fullmatch(rf"(\d+)\s*[{_SPAN_SEPARATORS}]\s*(\d+)", rest)
        if span is not None:
            return line_evidence(int(span.group(1)), int(span.group(2)))
        raise ValueError("use l<line> or <start>-<end> for a line range")

    span = re.fullmatch(rf"(\d+)\s*[{_SPAN_SEPARATORS}]\s*(\d+)", lowered)
    if span is not None:
        return line_evidence(int(span.group(1)), int(span.group(2)))

    candidate_match = re.fullmatch(r"([c#]?)(\d+)", lowered)
    if candidate_match is not None:
        prefix = candidate_match.group(1)
        number = int(candidate_match.group(2))
        if prefix in ("c", "#") or number <= len(candidates):
            if 1 <= number <= len(candidates):
                return candidates[number - 1].text
            raise ValueError(f"there is no candidate {number}; choose 1-{len(candidates)}")
        if 1 <= number <= len(lines):
            return line_evidence(number, number)
        raise ValueError(f"no candidate or line {number}")

    raise ValueError(
        "enter a candidate number, c<number>, l<line> or a start-end line range (or c to cancel)"
    )


def _extract_raw_amounts(sentence: str) -> list[_RawAmount]:
    """Return value-like numeric spans of ``sentence`` in order."""
    amounts: list[_RawAmount] = []
    for match in AMOUNT_RE.finditer(sentence):
        number = match.group("number")
        raw = _RawAmount(
            start=match.start(),
            end=match.end(),
            currency=match.group("currency"),
            sign=match.group("sign"),
            number=number,
            percent=match.group("percent"),
            scale=match.group("scale"),
        )
        if (
            raw.currency is not None
            or raw.percent is not None
            or raw.scale is not None
            or "." in number
            or "," in number
        ):
            amounts.append(raw)
    return amounts


def _normalize_raw_amount(
    raw: _RawAmount,
    *,
    scale_override: str | None,
    currency_override: str | None,
    metric: str,
    country: str | None,
) -> tuple[float, str, str | None] | None:
    """Normalise one raw amount through ``normalize_amount``; ``None`` on failure."""
    marker = raw.currency or currency_override
    value_text = ""
    if raw.currency is not None:
        value_text += raw.currency
    if raw.sign is not None:
        value_text += "-" if raw.sign in ("-", _MINUS) else raw.sign
    value_text += raw.number
    if raw.percent is not None:
        value_text += "%"
    scale = raw.scale.strip() if raw.scale is not None else scale_override
    if raw.percent is not None or (
        metric in ("gross_margin", "operating_margin") and marker is None
    ):
        unit_hint = "percent"
    elif metric in ("eps_diluted", "eps_adjusted"):
        currency_code = "CAD" if marker in ("C$", "CAD") else "USD"
        unit_hint = f"{currency_code}/shares"
    else:
        if marker in ("C$", "CAD"):
            currency_code = "CAD"
        elif marker in ("$", "US$", "USD"):
            currency_code = "USD"
        else:
            currency_code = "CAD" if country == "CA" else "USD"
        unit_hint = currency_code
    try:
        amount, unit, currency = normalize_amount(value_text, scale, unit_hint)
    except ValueError:
        return None
    if unit not in UNIT_CHOICES:
        return None
    return (amount, unit, currency)


def _find_metric(sentence: str) -> str:
    """Return the earliest metric phrase of ``sentence``, or ``"other"``."""
    matches: list[tuple[int, int, str]] = []
    for pattern in METRIC_PATTERNS:
        for match in pattern.finditer(sentence):
            phrase = match.group(0).strip()
            if phrase:
                matches.append((match.start(), -(match.end() - match.start()), phrase))
    if not matches:
        return "other"
    _, _, phrase = min(matches)
    return phrase


def _infer_period(
    sentence: str, *, fiscal_year_end_month: int, document_date: date
) -> tuple[str, int, int | None]:
    """Infer ``(period_type, fiscal_year, fiscal_quarter)`` from ``sentence``."""
    phrase_matches: list[tuple[int, int, str]] = []
    for pattern in PERIOD_PHRASE_PATTERNS:
        for match in pattern.finditer(sentence):
            phrase = match.group(0).strip()
            if phrase:
                phrase_matches.append((match.start(), -(match.end() - match.start()), phrase))
    for _, _, phrase in sorted(phrase_matches):
        parsed = parse_period(
            phrase,
            fiscal_year_end_month=fiscal_year_end_month,
            document_date=document_date,
        )
        if parsed is not None:
            return (parsed.period_type, parsed.fiscal_year, parsed.fiscal_quarter)
    parsed = parse_period(
        sentence,
        fiscal_year_end_month=fiscal_year_end_month,
        document_date=document_date,
    )
    if parsed is None:
        parsed = parse_period(
            "this year",
            fiscal_year_end_month=fiscal_year_end_month,
            document_date=document_date,
        )
    if parsed is None:  # pragma: no cover - "this year" always parses
        return ("FY", document_date.year, None)
    return (parsed.period_type, parsed.fiscal_year, parsed.fiscal_quarter)


def infer_item_defaults(
    evidence: str,
    *,
    fiscal_year_end_month: int,
    document_date: date,
    country: str | None = None,
) -> LabelItem:
    """Infer item defaults from one evidence sentence through ``normalize.py``.

    ``evidence`` is a verbatim sentence of the document text (non-empty, at
    most 500 characters), ``fiscal_year_end_month`` the issuer's fiscal year-end
    month 1-12 and ``document_date`` the publication date used to resolve
    relative period wording; ``country`` (``US`` or ``CA``) is the currency
    fallback for a bare number. Metric label and basis come from
    :func:`edgarpit.guidance.normalize.normalize_metric` on the earliest metric
    phrase in the sentence, amounts and units from
    :func:`edgarpit.guidance.normalize.normalize_amount` (whole units, percent
    points, per-share units), and the fiscal period from
    :func:`edgarpit.guidance.normalize.parse_period`. Returns a
    :class:`LabelItem` with ``evidence`` set verbatim. When no numeric amount
    is found ``low`` and ``high`` are ``None`` and the caller must edit the
    item; the same holds when the period wording has no parseable fiscal period
    (a full-year fallback for the fiscal year containing ``document_date`` is
    used). Raises ``ValueError`` for empty/oversized evidence or an invalid
    ``fiscal_year_end_month``.
    """
    if not evidence.strip():
        raise ValueError("evidence must not be empty")
    if len(evidence) > MAX_EVIDENCE_CHARS:
        raise ValueError(f"evidence is longer than {MAX_EVIDENCE_CHARS} characters")
    metric_text = _find_metric(evidence)
    metric, basis = normalize_metric(metric_text)
    period_type, fiscal_year, fiscal_quarter = _infer_period(
        evidence,
        fiscal_year_end_month=fiscal_year_end_month,
        document_date=document_date,
    )

    raw_amounts = _extract_raw_amounts(evidence)
    first_two: tuple[_RawAmount, _RawAmount] | None = None
    if len(raw_amounts) >= 2:
        gap = evidence[raw_amounts[0].end : raw_amounts[1].start]
        if RANGE_GAP_RE.fullmatch(gap) is not None:
            first_two = (raw_amounts[0], raw_amounts[1])

    normalized: list[tuple[float, str, str | None]] = []
    if first_two is not None:
        first, second = first_two
        first_scale = first.scale if first.scale is not None else second.scale
        second_scale = second.scale if second.scale is not None else first.scale
        first_currency = first.currency if first.currency is not None else second.currency
        second_currency = second.currency if second.currency is not None else first.currency
        for raw, scale, currency in (
            (first, first_scale, first_currency),
            (second, second_scale, second_currency),
        ):
            result = _normalize_raw_amount(
                raw,
                scale_override=scale,
                currency_override=currency,
                metric=metric,
                country=country,
            )
            if result is not None:
                normalized.append(result)
        if len(normalized) == 2 and (
            normalized[0][1] != normalized[1][1] or normalized[0][2] != normalized[1][2]
        ):
            normalized = normalized[:1]
    elif raw_amounts:
        first = raw_amounts[0]
        result = _normalize_raw_amount(
            first,
            scale_override=first.scale,
            currency_override=first.currency,
            metric=metric,
            country=country,
        )
        if result is not None:
            normalized.append(result)

    lowered = evidence.lower()
    range_pair = (
        len(normalized) == 2
        and RANGE_GAP_RE.fullmatch(evidence[raw_amounts[0].end : raw_amounts[1].start]) is not None
    )
    if AT_LEAST_RE.search(lowered) is not None:
        qualifier = "at_least"
    elif AT_MOST_RE.search(lowered) is not None:
        qualifier = "at_most"
    elif range_pair or (RANGE_WORD_RE.search(lowered) is not None and len(normalized) >= 2):
        qualifier = "range"
    elif APPROX_RE.search(lowered) is not None:
        qualifier = "approximately"
    else:
        qualifier = "point"

    if normalized:
        first_amount, first_unit, first_currency_value = normalized[0]
        if qualifier == "range" and len(normalized) == 2:
            second_amount = normalized[1][0]
            low = min(first_amount, second_amount)
            high = max(first_amount, second_amount)
        elif qualifier == "range":
            qualifier = "point"
            low = first_amount
            high = first_amount
        elif qualifier == "at_least":
            low = first_amount
            high = None
        elif qualifier == "at_most":
            low = None
            high = first_amount
        else:
            low = first_amount
            high = first_amount
        unit = first_unit
        currency = first_currency_value
    elif metric in ("gross_margin", "operating_margin"):
        low = None
        high = None
        unit = "percent"
        currency = None
    elif metric in ("eps_diluted", "eps_adjusted"):
        low = None
        high = None
        currency = "CAD" if country == "CA" else "USD"
        unit = f"{currency}/shares"
    else:
        low = None
        high = None
        currency = "CAD" if country == "CA" else "USD"
        unit = currency

    return LabelItem(
        metric=metric,
        metric_text=metric_text,
        basis=basis,
        period_type=period_type,
        fiscal_year=fiscal_year,
        fiscal_quarter=fiscal_quarter,
        low=low,
        high=high,
        qualifier=qualifier,
        unit=unit,
        currency=currency,
        evidence=evidence,
    )


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _currency_for_unit(unit: str) -> str | None:
    if unit == "percent":
        return None
    if unit.startswith("USD"):
        return "USD"
    if unit.startswith("CAD"):
        return "CAD"
    raise ValueError(f"unknown unit {unit!r}")


def validate_item_dict(data: Any, *, label: str, document_text: str | None) -> list[str]:
    """Validate one gold item object against the A-48 contract.

    ``data`` is the decoded JSON value, ``label`` the prefix for problem
    messages and ``document_text`` the cleaned document text when available
    (``None`` skips the evidence-substring check; callers report missing text
    separately). Returns a list of problems; an empty list means valid. Checks
    the field set, the A-45 enums, ``fiscal_quarter`` null exactly for ``FY``,
    finite numeric bounds with at least one bound and ``low <= high``,
    ``currency`` null exactly for ``percent`` and matching the unit prefix,
    and evidence length 1-500 and substring of ``document_text``.
    """
    if not isinstance(data, dict):
        return [f"{label}: item must be a JSON object"]
    problems: list[str] = []
    keys = set(data)
    expected = set(ITEM_FIELDS)
    missing = sorted(expected - keys)
    extra = sorted(keys - expected)
    if missing:
        problems.append(f"{label}: missing fields: {', '.join(missing)}")
    if extra:
        problems.append(f"{label}: unexpected fields: {', '.join(extra)}")

    def check_choice(field: str, choices: Sequence[str]) -> str | None:
        if field not in data:
            return None
        value = data[field]
        if not isinstance(value, str) or value not in choices:
            problems.append(f"{label}: {field} must be one of {', '.join(choices)}")
            return None
        return value

    check_choice("metric", METRIC_CHOICES)
    metric_text = data.get("metric_text")
    if "metric_text" in data and (not isinstance(metric_text, str) or not metric_text.strip()):
        problems.append(f"{label}: metric_text must be a non-empty string")
    check_choice("basis", BASIS_CHOICES)
    period_type = check_choice("period_type", PERIOD_CHOICES)
    check_choice("qualifier", QUALIFIER_CHOICES)
    unit = check_choice("unit", UNIT_CHOICES)

    if "fiscal_year" in data:
        year = data["fiscal_year"]
        if not isinstance(year, int) or isinstance(year, bool):
            problems.append(f"{label}: fiscal_year must be an integer")
    if "fiscal_quarter" in data:
        quarter = data["fiscal_quarter"]
        if quarter is not None and (
            not isinstance(quarter, int) or isinstance(quarter, bool) or not 1 <= quarter <= 4
        ):
            problems.append(f"{label}: fiscal_quarter must be 1-4 or null")
        if period_type == "FY" and quarter is not None:
            problems.append(f"{label}: fiscal_quarter must be null for period_type FY")
        if period_type == "Q" and quarter is None:
            problems.append(f"{label}: fiscal_quarter is required for period_type Q")

    low_value = data.get("low")
    high_value = data.get("high")
    low_ok = "low" in data and (low_value is None or _is_number(low_value))
    high_ok = "high" in data and (high_value is None or _is_number(high_value))
    if "low" in data and not low_ok:
        problems.append(f"{label}: low must be a finite number or null")
    if "high" in data and not high_ok:
        problems.append(f"{label}: high must be a finite number or null")
    if low_ok and high_ok and low_value is None and high_value is None:
        problems.append(f"{label}: at least one of low/high must be set")
    if (
        low_ok
        and high_ok
        and low_value is not None
        and high_value is not None
        and float(low_value) > float(high_value)
    ):
        problems.append(f"{label}: low must not exceed high")

    if "currency" in data:
        currency = data["currency"]
        if currency is not None and (
            not isinstance(currency, str) or currency not in GUIDANCE_CURRENCIES
        ):
            problems.append(f"{label}: currency must be USD, CAD or null")
        if unit is not None:
            if unit == "percent" and currency is not None:
                problems.append(f"{label}: currency must be null for unit percent")
            elif unit != "percent" and currency is None:
                problems.append(f"{label}: currency is required for unit {unit}")
            elif currency is not None and isinstance(currency, str):
                expected_currency = "USD" if unit.startswith("USD") else "CAD"
                if unit != "percent" and currency != expected_currency:
                    problems.append(f"{label}: currency {currency} does not match unit {unit}")
    if "evidence" in data:
        evidence = data["evidence"]
        if not isinstance(evidence, str):
            problems.append(f"{label}: evidence must be a string")
        else:
            if not 1 <= len(evidence) <= MAX_EVIDENCE_CHARS:
                problems.append(
                    f"{label}: evidence length must be 1-{MAX_EVIDENCE_CHARS}, got {len(evidence)}"
                )
            if document_text is not None and evidence not in document_text:
                problems.append(f"{label}: evidence is not a substring of the document text")
    return problems


def validate_doc_dict(data: Any, *, label: str, document_text: str | None) -> list[str]:
    """Validate one gold document object against the A-48 contract.

    ``data`` is the decoded JSON value, ``label`` the prefix for problem
    messages and ``document_text`` the cleaned text (``None`` skips evidence
    substring checks). Returns problems; an empty list means valid. Checks the
    identifiers, ``split`` (``dev``/``test``), ``has_guidance``/``items``
    consistency, optional string ``notes`` and every item through
    :func:`validate_item_dict`.
    """
    if not isinstance(data, dict):
        return [f"{label}: document must be a JSON object"]
    problems: list[str] = []
    keys = set(data)
    missing = sorted(set(DOC_REQUIRED_FIELDS) - keys)
    extra = sorted(keys - set(DOC_ALLOWED_FIELDS))
    if missing:
        problems.append(f"{label}: missing fields: {', '.join(missing)}")
    if extra:
        problems.append(f"{label}: unexpected fields: {', '.join(extra)}")

    if "accession" in data:
        accession = data["accession"]
        if not isinstance(accession, str) or not ACCESSION_RE.fullmatch(accession):
            problems.append(f"{label}: accession must match NNNNNNNNNN-YY-NNNNNN")
    if "document" in data:
        document = data["document"]
        if not isinstance(document, str) or not document or "/" in document or "\\" in document:
            problems.append(f"{label}: document must be a non-empty file name")
    if "cik" in data:
        cik = data["cik"]
        if not isinstance(cik, str) or not CIK_RE.fullmatch(cik):
            problems.append(f"{label}: cik must be 10 digits")
    if "ticker" in data:
        ticker = data["ticker"]
        if not isinstance(ticker, str) or not ticker.strip():
            problems.append(f"{label}: ticker must be a non-empty string")
    if "split" in data:
        split = data["split"]
        if not isinstance(split, str) or split not in SPLIT_NAMES:
            problems.append(f"{label}: split must be dev or test")
    has_guidance: bool | None = None
    if "has_guidance" in data:
        raw_has_guidance = data["has_guidance"]
        if not isinstance(raw_has_guidance, bool):
            problems.append(f"{label}: has_guidance must be a boolean")
        else:
            has_guidance = raw_has_guidance
    if "notes" in data and not isinstance(data["notes"], str):
        problems.append(f"{label}: notes must be a string")

    raw_items = data.get("items")
    items_list: list[Any] | None = None
    if "items" in data:
        if not isinstance(raw_items, list):
            problems.append(f"{label}: items must be a list")
        else:
            items_list = raw_items
    if has_guidance is False and items_list:
        problems.append(f"{label}: has_guidance false requires an empty items list")
    if has_guidance is True and items_list is not None and len(items_list) == 0:
        problems.append(f"{label}: has_guidance true requires at least one item")
    if items_list is not None:
        for item_no, item in enumerate(items_list, start=1):
            problems.extend(
                validate_item_dict(
                    item,
                    label=f"{label} item {item_no}",
                    document_text=document_text,
                )
            )
    return problems


def _docs_dir_for_check(gold: Path) -> Path:
    """Return the cleaned-text directory used by ``check_gold``.

    ``DEFAULT_DOCS_DIR`` (relative to the working directory, normally
    ``tests/fixtures/guidance/docs``) wins when it exists; otherwise a
    repository-style ``tests/fixtures/guidance/docs`` beside ``gold`` or a
    ``docs`` sibling is tried, falling back to ``DEFAULT_DOCS_DIR``.
    """
    candidates = [
        DEFAULT_DOCS_DIR,
        gold.parent / "docs",
        gold.parent.parent / "tests" / "fixtures" / "guidance" / "docs",
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return DEFAULT_DOCS_DIR


def _read_document_text(docs_dir: Path, key: tuple[str, str]) -> str:
    """Read the cleaned text of ``key`` under ``docs_dir``; raises ``OSError``."""
    accession, document = key
    path = docs_dir / f"{accession}__{document}.txt"
    return path.read_text(encoding="utf-8")


def check_gold(gold: Path) -> None:
    """Validate a gold JSONL file, print counts and exit non-zero on problems.

    ``gold`` is a gold JSONL file in the A-48 shape: one object per document
    with identifiers, ``has_guidance``, A-45-shaped ``items`` and ``notes``.
    Validates the schema, period/unit consistency, evidence substrings against
    the cleaned texts under :func:`_docs_dir_for_check`, duplicate documents
    and the ``has_guidance``/``items`` consistency. On a valid file prints the
    document, split, guidance, item and metric counts and returns ``None``. On
    any problem prints the numbered problems and raises ``typer.Exit(code=1)``;
    raises ``OSError`` when ``gold`` cannot be read.
    """
    problems: list[str] = []
    docs: list[LabelDoc] = []
    seen: set[tuple[str, str]] = set()
    docs_dir = _docs_dir_for_check(gold)
    text_cache: dict[tuple[str, str], str | None] = {}
    with gold.open(encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            if not line.strip():
                problems.append(f"line {line_no}: blank line is not a JSON object")
                continue
            try:
                decoded: Any = json.loads(line)
            except json.JSONDecodeError as error:
                problems.append(f"line {line_no}: invalid JSON: {error.msg}")
                continue
            if not isinstance(decoded, dict):
                problems.append(f"line {line_no}: document must be a JSON object")
                continue
            accession = decoded.get("accession")
            document = decoded.get("document")
            doc_label = f"line {line_no}"
            if isinstance(accession, str) and isinstance(document, str) and document:
                doc_label = f"line {line_no} ({accession} / {document})"
                key = (accession, document)
                if key in seen:
                    problems.append(f"{doc_label}: duplicate document")
                seen.add(key)
                if key not in text_cache:
                    try:
                        text_cache[key] = _read_document_text(docs_dir, key)
                    except OSError:
                        text_cache[key] = None
                text = text_cache[key]
                if text is None:
                    problems.append(f"{doc_label}: text file not found under {docs_dir}")
            else:
                text = None
            doc_problems = validate_doc_dict(decoded, label=doc_label, document_text=text)
            problems.extend(doc_problems)
            if not doc_problems:
                docs.append(LabelDoc.from_dict(decoded))

    if problems:
        typer.echo(f"Problems: {len(problems)}")
        for problem in problems:
            typer.echo(f"  - {problem}")
        raise typer.Exit(code=1)

    split_counts = Counter(doc.split for doc in docs)
    with_guidance = sum(1 for doc in docs if doc.has_guidance)
    items = [item for doc in docs for item in doc.items]
    qualifier_counts = Counter(item.qualifier for item in items)
    metric_counts = Counter(item.metric for item in items)
    typer.echo(
        f"documents: {len(docs)} "
        f"(dev {split_counts.get('dev', 0)}, test {split_counts.get('test', 0)})"
    )
    typer.echo(f"with guidance: {with_guidance}; without guidance: {len(docs) - with_guidance}")
    typer.echo(
        f"items: {len(items)} "
        f"(range {qualifier_counts.get('range', 0)}, "
        f"point {qualifier_counts.get('point', 0)})"
    )
    metric_parts = ", ".join(
        f"{metric}={metric_counts[metric]}" for metric in sorted(metric_counts)
    )
    typer.echo("metrics: " + metric_parts if metric_parts else "metrics: (none)")


def _load_gold_store(gold: Path) -> _GoldStore:
    """Read an existing gold JSONL file into a store; empty when missing."""
    if not gold.exists():
        return _GoldStore()
    docs: list[LabelDoc] = []
    with gold.open(encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                decoded: Any = json.loads(line)
            except json.JSONDecodeError as error:
                raise ValueError(f"{gold} line {line_no}: invalid JSON: {error.msg}") from error
            problems = validate_doc_dict(
                decoded, label=f"{gold} line {line_no}", document_text=None
            )
            if problems:
                raise ValueError(
                    f"{gold} line {line_no} is malformed; run 'edgarpit label --check "
                    f"--gold {gold}' for details: {problems[0]}"
                )
            docs.append(LabelDoc.from_dict(cast(Mapping[str, Any], decoded)))
    return _GoldStore(docs)


def atomic_write_gold(path: Path, docs: Sequence[LabelDoc]) -> None:
    """Atomically rewrite ``path`` with ``docs``, one canonical JSON object per line.

    Writes to a temporary file in the same directory, fsyncs it, preserves the
    existing file mode (``0o644`` for a new file) and calls ``os.replace``; the
    parent directory is fsynced when the platform allows it. On any error the
    temporary file is removed and the previous ``path`` is left untouched.
    Raises ``OSError`` on I/O failure.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = (path.stat().st_mode & 0o777) if path.exists() else 0o644
    payload = "".join(
        json.dumps(doc.to_dict(), ensure_ascii=False, allow_nan=False) + "\n" for doc in docs
    )
    file_descriptor, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(file_descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, existing_mode)
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    try:
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _read_line(prompt: str) -> str:
    """Read one line from standard input; raises ``_InputClosed`` on EOF."""
    try:
        return input(prompt)
    except EOFError as error:
        raise _InputClosed from error


def _use_color() -> bool:
    """Return whether ANSI highlighting should be used for the terminal."""
    return (
        sys.stdout.isatty() and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"
    )


def _emit_page(page: str, *, color: bool) -> None:
    """Show ``page`` through the pager on a terminal, or print it otherwise."""
    if sys.stdout.isatty():
        click.echo_via_pager(page, color=color)
    else:
        typer.echo(page)


def _format_number(value: float | None) -> str:
    """Format a bound for display (``none``, grouped integer or short float)."""
    if value is None:
        return "none"
    if float(value).is_integer():
        return f"{int(value):,}"
    return f"{value:,.4f}".rstrip("0").rstrip(".")


def _format_item_line(position: int, item: LabelItem) -> str:
    """Return one readable line describing ``item`` for the item list."""
    quarter = f" Q{item.fiscal_quarter}" if item.fiscal_quarter is not None else ""
    evidence_snippet = " ".join(item.evidence.split())
    if len(evidence_snippet) > 100:
        evidence_snippet = evidence_snippet[:97] + "..."
    return (
        f"  {position}. {item.metric} ({item.metric_text!r}, {item.basis}) "
        f"{item.period_type} {item.fiscal_year}{quarter} "
        f"low={_format_number(item.low)} high={_format_number(item.high)} "
        f"{item.qualifier} {item.unit} evidence={evidence_snippet!r}"
    )


def _show_items(draft: _Draft) -> None:
    """Print the current document's in-memory item list."""
    if not draft.items:
        typer.echo("Items: (none)")
        return
    typer.echo(f"Items ({len(draft.items)}):")
    for position, item in enumerate(draft.items, start=1):
        typer.echo(_format_item_line(position, item))


def _format_defaults(item: LabelItem) -> str:
    """Return a compact summary of inferred item defaults."""
    quarter = f" Q{item.fiscal_quarter}" if item.fiscal_quarter is not None else ""
    return (
        "Inferred item:\n"
        f"  metric: {item.metric} (label {item.metric_text!r}); basis: {item.basis}\n"
        f"  period: {item.period_type} {item.fiscal_year}{quarter}\n"
        f"  low: {_format_number(item.low)}; high: {_format_number(item.high)}; "
        f"qualifier: {item.qualifier}\n"
        f"  unit: {item.unit}; currency: {item.currency or 'none'}\n"
        f"  evidence: {' '.join(item.evidence.split())!r}"
    )


def _choose_choice(name: str, choices: Sequence[str], default: str) -> str:
    """Prompt for a menu choice, accepting a number, name or empty default."""
    options = ", ".join(f"{index + 1}={choice}" for index, choice in enumerate(choices))
    while True:
        raw = _read_line(f"{name} [{default}] ({options}) > ").strip()
        if not raw:
            return default
        if raw in choices:
            return raw
        normalized = raw.lower().replace("-", "_").replace(" ", "_")
        for choice in choices:
            if normalized == choice.lower():
                return choice
        if raw.isdigit():
            index = int(raw)
            if 1 <= index <= len(choices):
                return choices[index - 1]
        typer.echo(f"  choose one of: {', '.join(choices)}")


def _parse_number_text(raw: str) -> float:
    """Parse a numeric answer with optional comma groups and a scale word."""
    text = raw.strip().replace("$", "").replace(",", "")
    match = _NUMBER_WITH_SCALE_RE.fullmatch(text)
    if match is None:
        raise ValueError(f"cannot parse number {raw!r}")
    magnitude = float(match.group("number"))
    scale = match.group("scale")
    if scale is not None:
        magnitude *= _SCALE_FACTORS[scale.lower()]
    if not math.isfinite(magnitude):
        raise ValueError(f"number {raw!r} is not finite")
    return magnitude


def _prompt_optional_number(field: str, default: float | None) -> float | None:
    """Prompt for a number or ``-``/``none`` for a null bound."""
    default_text = _format_number(default) if default is not None else "none"
    while True:
        raw = _read_line(f"{field} [{default_text}; '-' for none] > ").strip()
        if not raw:
            return default
        if raw.lower() in ("-", "none", "null"):
            return None
        try:
            return _parse_number_text(raw)
        except ValueError as error:
            typer.echo(f"  {error}")


def _prompt_year(default: int) -> int:
    """Prompt for a fiscal year integer in 1900-2200."""
    while True:
        raw = _read_line(f"fiscal_year [{default}] > ").strip()
        if not raw:
            return default
        try:
            year = int(raw.replace(",", ""))
        except ValueError:
            typer.echo("  enter a four-digit year")
            continue
        if not 1900 <= year <= 2200:
            typer.echo("  enter a year between 1900 and 2200")
            continue
        return year


def _prompt_quarter(default: int | None) -> int:
    """Prompt for a fiscal quarter 1-4."""
    fallback = default if default is not None and 1 <= default <= 4 else 1
    while True:
        raw = _read_line(f"fiscal_quarter [{fallback}] > ").strip()
        if not raw:
            return fallback
        try:
            quarter = int(raw)
        except ValueError:
            typer.echo("  enter 1, 2, 3 or 4")
            continue
        if not 1 <= quarter <= 4:
            typer.echo("  enter 1, 2, 3 or 4")
            continue
        return quarter


def _prompt_evidence(
    text: str,
    candidates: Sequence[Candidate],
    *,
    default_evidence: str | None,
) -> str | None:
    """Prompt for evidence until valid; returns ``None`` when cancelled."""
    if default_evidence is not None:
        hint = "Enter keeps current"
    elif candidates:
        hint = "Enter picks candidate 1"
    else:
        hint = "line range e.g. 12-14"
    while True:
        raw = _read_line(f"Evidence (candidate #, c<#>, l<line>, start-end; {hint}; c=cancel) > ")
        try:
            evidence = resolve_evidence(
                raw,
                text,
                candidates,
                default_evidence=default_evidence,
            )
        except ValueError as error:
            typer.echo(f"  {error}")
            continue
        return evidence


def _show_menus() -> None:
    """Print the item field menus once per edit session."""
    typer.echo(
        "Metric menu: "
        + ", ".join(f"{index + 1}={name}" for index, name in enumerate(METRIC_CHOICES))
    )
    typer.echo(
        "Basis: "
        + ", ".join(f"{index + 1}={name}" for index, name in enumerate(BASIS_CHOICES))
        + " | Period: 1=FY, 2=Q | Qualifier: "
        + ", ".join(f"{index + 1}={name}" for index, name in enumerate(QUALIFIER_CHOICES))
    )
    typer.echo(
        "Unit: " + ", ".join(f"{index + 1}={name}" for index, name in enumerate(UNIT_CHOICES))
    )


def _edit_item_fields(
    default_item: LabelItem,
    *,
    text: str,
    candidates: Sequence[Candidate],
) -> LabelItem | None:
    """Prompt every item field prefilled from ``default_item``; ``None`` cancels."""
    typer.echo("Edit item (Enter keeps the value in brackets; evidence c cancels):")
    _show_menus()
    evidence = _prompt_evidence(text, candidates, default_evidence=default_item.evidence)
    if evidence is None:
        return None
    while True:
        raw_metric_text = _read_line(f"metric_text [{default_item.metric_text}] > ").strip()
        metric_text = raw_metric_text or default_item.metric_text
        if metric_text:
            break
        typer.echo("  metric_text must not be empty")
    metric = _choose_choice("metric", METRIC_CHOICES, default_item.metric)
    basis = _choose_choice("basis", BASIS_CHOICES, default_item.basis)
    period_type = _choose_choice("period_type", PERIOD_CHOICES, default_item.period_type)
    fiscal_year = _prompt_year(default_item.fiscal_year)
    fiscal_quarter = _prompt_quarter(default_item.fiscal_quarter) if period_type == "Q" else None
    while True:
        low = _prompt_optional_number("low", default_item.low)
        high = _prompt_optional_number("high", default_item.high)
        if low is None and high is None:
            typer.echo("  at least one of low/high is required")
            continue
        if low is not None and high is not None and low > high:
            typer.echo("  low must not exceed high")
            continue
        break
    qualifier = _choose_choice("qualifier", QUALIFIER_CHOICES, default_item.qualifier)
    unit = _choose_choice("unit", UNIT_CHOICES, default_item.unit)
    currency = _currency_for_unit(unit)
    return LabelItem(
        metric=metric,
        metric_text=metric_text,
        basis=basis,
        period_type=period_type,
        fiscal_year=fiscal_year,
        fiscal_quarter=fiscal_quarter,
        low=low,
        high=high,
        qualifier=qualifier,
        unit=unit,
        currency=currency,
        evidence=evidence,
    )


def _collect_new_item(
    row: SampleRow,
    *,
    text: str,
    candidates: Sequence[Candidate],
) -> LabelItem | None:
    """Collect one new item: evidence, inferred defaults, accept-or-edit."""
    evidence = _prompt_evidence(text, candidates, default_evidence=None)
    if evidence is None:
        typer.echo("Item cancelled.")
        return None
    try:
        defaults = infer_item_defaults(
            evidence,
            fiscal_year_end_month=row.fiscal_year_end_month,
            document_date=row.document_date,
            country=row.country,
        )
    except ValueError as error:
        typer.echo(f"  {error}")
        return None
    problems = validate_item_dict(defaults.to_dict(), label="inferred item", document_text=text)
    if problems:
        typer.echo(_format_defaults(defaults))
        typer.echo("  Defaults need attention: " + "; ".join(problems) + " — edit the fields.")
        return _edit_item_fields(defaults, text=text, candidates=candidates)
    while True:
        typer.echo(_format_defaults(defaults))
        raw = _read_line("Accept this item? [Enter=yes, e=edit, c=cancel] > ").strip().lower()
        if raw in ("", "y", "yes"):
            return defaults
        if raw in ("e", "edit", "n", "no"):
            return _edit_item_fields(defaults, text=text, candidates=candidates)
        if raw in ("c", "cancel"):
            typer.echo("Item cancelled.")
            return None
        typer.echo("  Enter=accept, e=edit, c=cancel.")


def _choose_item_index(draft: _Draft, action: str) -> int | None:
    """Prompt for a 1-based item number to edit or delete; ``None`` cancels."""
    if not draft.items:
        typer.echo(f"Items: (none) — nothing to {action}.")
        return None
    _show_items(draft)
    while True:
        raw = (
            _read_line(f"Item number to {action} (1-{len(draft.items)}; c=cancel) > ")
            .strip()
            .lower()
        )
        if raw in ("", "c", "cancel"):
            return None
        if raw.isdigit():
            index = int(raw)
            if 1 <= index <= len(draft.items):
                return index - 1
        typer.echo(f"  enter a number from 1 to {len(draft.items)} or c")


def _prompt_action(draft: _Draft) -> str:
    """Prompt for the per-document action; returns its canonical name."""
    mapping = {
        "a": "add",
        "add": "add",
        "e": "edit",
        "edit": "edit",
        "d": "delete",
        "del": "delete",
        "delete": "delete",
        "f": "finish",
        "finish": "finish",
        "save": "finish",
        "n": "no",
        "no": "no",
        "none": "no",
        "s": "skip",
        "skip": "skip",
        "b": "back",
        "back": "back",
        "q": "quit",
        "quit": "quit",
        "h": "help",
        "help": "help",
        "?": "help",
    }
    finish_hint = "Enter=finish " if draft.items else ""
    while True:
        raw = (
            _read_line(
                f"Action {finish_hint}[a]dd [e]dit [d]elete [f]inish [n]o guidance "
                "[s]kip [b]ack [q]uit [h]elp > "
            )
            .strip()
            .lower()
        )
        if raw == "" and draft.items:
            return "finish"
        if raw == "":
            typer.echo("  press a to add an item or n for no guidance")
            continue
        action = mapping.get(raw)
        if action is not None:
            return action
        typer.echo(f"  unknown action {raw!r}; press h for help")


def _echo_help() -> None:
    """Print the per-document key help."""
    typer.echo(
        "  a add item | e edit item | d delete item | f or Enter finish/save document | "
        "n no guidance | s skip to come back later | b back to previous document | "
        "q quit (confirmed documents are always saved)"
    )


def _draft_from_doc(doc: LabelDoc | None) -> _Draft:
    """Return a fresh editable draft loaded from a gold document."""
    if doc is None:
        return _Draft(items=[])
    return _Draft(items=list(doc.items), notes=doc.notes, dirty=False)


def _progress(
    rows: Sequence[SampleRow], store: _GoldStore
) -> tuple[dict[str, int], dict[str, int]]:
    """Return ``(done, total)`` counts per split for the sample rows."""
    total = Counter(row.split for row in rows)
    done = Counter(row.split for row in rows if row.key in store)
    return (
        {name: done.get(name, 0) for name in SPLIT_NAMES},
        {name: total.get(name, 0) for name in SPLIT_NAMES},
    )


def _save_document(
    store: _GoldStore,
    gold: Path,
    row: SampleRow,
    draft: _Draft,
    *,
    has_guidance: bool,
    duration: float,
) -> None:
    """Write one confirmed document to ``store`` and atomically to ``gold``."""
    items = tuple(draft.items) if has_guidance else ()
    doc = LabelDoc(
        accession=row.accession,
        document=row.document,
        cik=row.cik,
        ticker=row.ticker,
        split=row.split,
        has_guidance=has_guidance,
        items=items,
        notes=draft.notes,
    )
    previous = store.get(row.key)
    store.upsert(doc)
    try:
        atomic_write_gold(gold, store.docs())
    except BaseException:
        if previous is None:
            store.remove(row.key)
        else:
            store.upsert(previous)
        raise
    count_text = f"{len(items)} item(s)" if has_guidance else "no guidance"
    typer.echo(
        f"Saved {row.ticker} {row.accession} ({count_text}) in "
        f"{_format_duration(duration)} -> {gold}"
    )


def run_labeller(sample: Path, gold: Path, *, docs_dir: Path) -> None:
    """Label the unlabelled documents of ``sample`` into ``gold``.

    ``sample`` is the sample CSV (see :func:`load_sample`), ``gold`` the output
    gold JSONL file and ``docs_dir`` the directory holding one cleaned text
    file per document named ``<accession>__<document>.txt``. Documents already
    present in ``gold`` are skipped at start so an interrupted session resumes
    at the first unlabelled document in sample order. Each document shows its
    header (ticker, date, split progress, time per document), numbered
    candidate sentences first and the numbered text in a pager; ``a`` adds an
    item prefilled from the evidence sentence through the normaliser, ``e`` and
    ``d`` edit or delete an item, ``f``/Enter saves a document with guidance,
    ``n`` saves no guidance, ``s`` skips (to come back later), ``b`` goes back
    to the previous document, ``q`` quits. Every confirmed document is written
    immediately and atomically to ``gold`` via :func:`atomic_write_gold`, so a
    crash never loses finished work. Returns ``None``; raises ``OSError`` for
    missing sample/text files before the affected document, ``ValueError`` for
    malformed sample or existing gold files, and propagates I/O failures from
    the atomic write.
    """
    rows = load_sample(sample)
    store = _load_gold_store(gold)
    pending: deque[int] = deque(index for index, row in enumerate(rows) if row.key not in store)
    if not pending:
        typer.echo(f"All {len(rows)} sample documents are already labelled in {gold}.")
        return
    text_cache: dict[tuple[str, str], str] = {}
    drafts: dict[int, _Draft] = {}
    history: list[int] = []
    durations: list[float] = []
    last_duration: float | None = None
    current: int | None = None
    try:
        while True:
            if current is None:
                if not pending:
                    typer.echo(f"All {len(rows)} sample documents are labelled in {gold}.")
                    return
                current = pending.popleft()
            active: int = current
            row = rows[active]
            if row.key not in text_cache:
                text_cache[row.key] = _read_document_text(docs_dir, row.key)
            text = text_cache[row.key]
            candidates = find_candidates(text)
            draft = drafts.get(active)
            if draft is None:
                draft = _draft_from_doc(store.get(row.key))
                drafts[active] = draft
            split_done, split_total = _progress(rows, store)
            started = _clock()
            average = (sum(durations) / len(durations)) if durations else None
            color = _use_color()
            page = render_page(
                row,
                text,
                candidates,
                index=active + 1,
                total=len(rows),
                split_done=split_done,
                split_total=split_total,
                last_duration=last_duration,
                avg_duration=average,
                color=color,
            )
            _emit_page(page, color=color)
            moved = False
            while not moved:
                _show_items(draft)
                action = _prompt_action(draft)
                if action == "add":
                    new_item = _collect_new_item(row, text=text, candidates=candidates)
                    if new_item is not None:
                        draft.items.append(new_item)
                        draft.dirty = True
                        typer.echo("  item added.")
                elif action == "edit":
                    index_to_edit = _choose_item_index(draft, "edit")
                    if index_to_edit is not None:
                        edited = _edit_item_fields(
                            draft.items[index_to_edit], text=text, candidates=candidates
                        )
                        if edited is not None:
                            draft.items[index_to_edit] = edited
                            draft.dirty = True
                            typer.echo("  item updated.")
                elif action == "delete":
                    index_to_delete = _choose_item_index(draft, "delete")
                    if index_to_delete is not None:
                        deleted = draft.items.pop(index_to_delete)
                        draft.dirty = True
                        typer.echo(f"  deleted item: {deleted.metric}")
                elif action == "finish":
                    if not draft.items:
                        typer.echo("  no items yet: add with a or save with n for no guidance.")
                        continue
                    elapsed = _clock() - started
                    _save_document(
                        store,
                        gold,
                        row,
                        draft,
                        has_guidance=True,
                        duration=elapsed,
                    )
                    durations.append(elapsed)
                    last_duration = elapsed
                    drafts.pop(active, None)
                    history.append(active)
                    current = None
                    moved = True
                elif action == "no":
                    if draft.items:
                        confirm = (
                            _read_line(
                                f"Discard {len(draft.items)} item(s) and save as no guidance? "
                                "[y/N] > "
                            )
                            .strip()
                            .lower()
                        )
                        if confirm not in ("y", "yes"):
                            typer.echo("  kept items.")
                            continue
                    elapsed = _clock() - started
                    _save_document(
                        store,
                        gold,
                        row,
                        draft,
                        has_guidance=False,
                        duration=elapsed,
                    )
                    durations.append(elapsed)
                    last_duration = elapsed
                    drafts.pop(active, None)
                    history.append(active)
                    current = None
                    moved = True
                elif action == "skip":
                    if row.key in store:
                        drafts.pop(active, None)
                    if row.key not in store and active not in pending:
                        pending.append(active)
                    history.append(active)
                    typer.echo(f"Skipped {row.ticker}; it will come back later.")
                    current = None
                    moved = True
                elif action == "back":
                    if not history:
                        typer.echo("No previous document in this session.")
                        continue
                    if (draft.dirty or row.key not in store) and active not in pending:
                        pending.appendleft(active)
                    previous = history.pop()
                    if previous in pending:
                        pending.remove(previous)
                    drafts[active] = draft
                    typer.echo("Back to previous document.")
                    current = previous
                    moved = True
                elif action == "quit":
                    if draft.dirty:
                        confirm = (
                            _read_line(
                                "Discard unsaved changes in this document and quit? [y/N] > "
                            )
                            .strip()
                            .lower()
                        )
                        if confirm not in ("y", "yes"):
                            typer.echo("  staying on this document.")
                            continue
                    typer.echo(f"Quit; confirmed documents are saved in {gold}.")
                    return
                elif action == "help":
                    _echo_help()
    except (_InputClosed, KeyboardInterrupt):
        typer.echo(f"\nStopped; confirmed documents are saved in {gold}.")
        return
