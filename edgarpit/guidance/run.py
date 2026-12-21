"""Run guidance extraction over the press releases stored in a database (A-50).

``extract_guidance`` is the body of ``edgarpit extract-guidance``: it selects
``EX-99.1`` documents of Item 2.02 filings from the database, builds a
:class:`~edgarpit.guidance.llm_extract.DocContext` per document and, for the
LLM source, calls the provider in the requested mode (recording responses into
the raw cache under ``data_dir``). The regex source is a dry run reporting the
counts its deterministic baseline would produce at build time; regular builds
derive both sources from the raw cache and the stored text.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal

from edgarpit.llm.provider import ProviderMode


@dataclass(frozen=True)
class ExtractRunReport:
    """Counts from one ``extract_guidance`` run.

    ``documents`` is the number of press-release documents selected and
    processed, ``requests`` the number of provider requests actually sent,
    ``cached`` the number answered from the raw cache, ``items`` the number of
    guidance rows kept, ``dropped`` the number of parsed items dropped and
    ``failures`` the number of documents that failed. All counts are whole
    numbers (default ``0``).
    """

    documents: int = 0
    requests: int = 0
    cached: int = 0
    items: int = 0
    dropped: int = 0
    failures: int = 0


def extract_guidance(
    db: Path,
    data_dir: Path,
    *,
    source: Literal["llm", "regex"],
    mode: ProviderMode = "recorded",
    since: date | None = None,
    limit: int | None = None,
    accessions: Sequence[str] | None = None,
) -> ExtractRunReport:
    """Run guidance extraction over the database's Item 2.02 press releases.

    ``db`` is the built DuckDB database (read-only) whose ``main.filings_text``
    and ``main.events_8k`` select the ``EX-99.1`` documents of filings carrying
    item 2.02; ``data_dir`` is the raw-cache root whose ``llm`` endpoint the
    provider reads or records into. ``source`` is ``llm`` or ``regex``. For
    ``llm``, ``mode`` is the provider mode (``recorded`` default, ``record`` or
    ``live``); ``since`` keeps filings accepted on or after that UTC date,
    ``limit`` caps the number of documents processed and ``accessions``
    restricts the run to those filing accessions when given. The regex source
    makes no provider requests and reports the counts of its deterministic
    baseline (its rows are derived at build time, not stored by this command).
    Returns an :class:`ExtractRunReport`; ``ValueError`` signals a malformed
    argument or missing input and provider errors are counted as failures.
    Raises ``NotImplementedError`` until implemented.
    """
    raise NotImplementedError("extract_guidance is not implemented yet")
