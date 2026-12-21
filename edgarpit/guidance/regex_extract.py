"""Deterministic regex baseline for forward guidance (decision A-47).

The regex extractor reads the same cleaned ``EX-99.1`` text as the LLM path and
uses the same normaliser, so both sources produce rows valid under
``GuidanceSchema`` with the same units and fiscal-period rules. It makes no
network or provider calls and is deterministic: the same text always yields the
same frame.
"""

from __future__ import annotations

import polars as pl

from edgarpit.guidance.llm_extract import DocContext

REGEX_VERSION = "regex-v1"


def extract_regex(text: str, ctx: DocContext) -> pl.DataFrame:
    """Extract guidance items from one press release with pattern rules.

    ``text`` is the cleaned ``EX-99.1`` document text and ``ctx`` the filing
    metadata (CIK, accession, document, acceptance time and imputed flag,
    fiscal year-end month and document date) copied into the rows. Returns a
    Polars frame valid under ``GuidanceSchema`` with ``source='regex'``,
    ``extractor_version=REGEX_VERSION`` and ``item_no`` numbered 1..n in
    document order; every row's ``evidence`` is the matched sentence, a
    verbatim substring of ``text`` of at most 500 characters. The result is
    deterministic. Raises ``NotImplementedError`` until implemented.
    """
    raise NotImplementedError("extract_regex is not implemented yet")
