"""LLM guidance extractor: versioned prompt, parsing and evidence guard (decision A-47).

``build_messages`` turns cleaned press-release text into the chat messages for
the current prompt version, ``parse_response`` turns the assistant's JSON reply
into ``raw.guidance`` rows after strict validation and normalisation, and
``extract_llm`` makes the one provider call per document. Items whose evidence
is not found in the source text are dropped and counted, never kept.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

import polars as pl

from edgarpit.llm.provider import LLMProvider, Message

PROMPT_VERSION = "prompt-v1"


@dataclass(frozen=True)
class DocContext:
    """The filing metadata a document's guidance rows inherit.

    ``cik`` is the issuer's zero-padded CIK, ``accession`` and ``document`` the
    filing's accession and the ``EX-99.1`` file name (for example
    ``aapl-20251030.htm``), ``acceptance_ts`` the filing's UTC acceptance time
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


def build_messages(text: str) -> list[Message]:
    """Build the chat messages for one document's cleaned ``EX-99.1`` text.

    ``text`` is the cleaned press-release text as stored in ``raw.filings_text``.
    Returns the system message (the ``prompt-v1`` instructions and JSON output
    schema) followed by one user message carrying the selected text passages,
    guidance-bearing sentences first and the rest after, capped at a documented
    character budget of about 12 000 characters (near 3 000 input tokens).
    Raises ``NotImplementedError`` until implemented.
    """
    raise NotImplementedError("build_messages is not implemented yet")


def parse_response(content: str, text: str, ctx: DocContext) -> tuple[pl.DataFrame, ExtractStats]:
    """Parse one assistant JSON reply into ``raw.guidance`` rows and counts.

    ``content`` is the provider's reply (strict JSON, or a JSON object inside a
    Markdown code fence), ``text`` the cleaned document text the reply was
    produced from and ``ctx`` the filing metadata copied into each row. Items
    are validated against the A-45 JSON schema, normalised through
    :mod:`edgarpit.guidance.normalize` (amounts, units, periods, metrics), and
    an item whose ``evidence`` is not a substring of ``text`` (ignoring
    whitespace differences) is dropped and counted in ``dropped_no_evidence``;
    schema or normalisation failures are counted in ``dropped_invalid``. Kept
    items are numbered 1..n in document order in ``item_no``. Returns a Polars
    frame valid under ``GuidanceSchema`` with ``source='llm'`` and
    ``extractor_version=PROMPT_VERSION``, and the :class:`ExtractStats`.
    Raises ``NotImplementedError`` until implemented.
    """
    raise NotImplementedError("parse_response is not implemented yet")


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
    (``LLMProviderError``) propagate. Raises ``NotImplementedError`` until
    implemented.
    """
    raise NotImplementedError("extract_llm is not implemented yet")
