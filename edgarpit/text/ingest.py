"""Build ``raw.filings_text`` from a raw cache (decision A-31)."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Sequence
from typing import Any

import polars as pl

from edgarpit.rawcache import RawCache, document_key
from edgarpit.schemas import UNSEGMENTED, FilingsTextSchema
from edgarpit.text import clean, discover, segment

LOGGER = logging.getLogger("edgarpit.text.ingest")

# ``raw.filings_text`` in the staging contract's order (decision A-31). The
# ingest builds the rows with these dtypes so an empty result is still valid.
_TEXT_DTYPES: dict[str, pl.DataType | type[pl.DataType]] = {
    "cik": pl.String,
    "accession": pl.String,
    "acceptance_ts": pl.Datetime("us", "UTC"),
    "ts_imputed": pl.Boolean,
    "document": pl.String,
    "doc_type": pl.String,
    "section": pl.String,
    "section_order": pl.Int64,
    "text": pl.String,
    "sha256": pl.String,
    "char_count": pl.Int64,
}

_TEXT_COLUMNS = list(_TEXT_DTYPES)

# Documents the text pipeline can read: HTML markup and plain text. An
# ``EX-99.1`` can also be a PDF (7 of the 13,883 documents in the 250-issuer
# live cache fetched on 2026-10-29), which carries no markup and no plain text;
# converting its bytes would produce garbage or, on a compressed stream, a
# RecursionError in the HTML renderer. Those documents stay in the raw cache as
# fetched evidence and contribute no ``raw.filings_text`` row.
_TEXT_SUFFIXES = (".htm", ".html", ".txt")


def _is_text_document(filename: str) -> bool:
    """True when ``filename`` is an HTML or plain-text document (case-insensitive)."""
    return filename.strip().lower().endswith(_TEXT_SUFFIXES)


def _frame(rows: list[tuple[object, ...]]) -> pl.DataFrame:
    """Return ``rows`` as a ``raw.filings_text`` frame in contract column order.

    An empty ``rows`` yields a frame with the contract's columns and dtypes, so
    a filing without extractable text is a valid empty table rather than an
    untyped frame.
    """
    return pl.DataFrame(rows, schema=_TEXT_DTYPES, orient="row").select(_TEXT_COLUMNS)


def _filing_row(filings: pl.DataFrame, accession: str) -> dict[str, Any]:
    """Return the one ``filings`` row of ``accession`` with a usable acceptance time.

    ``filings`` is a frame carrying the ``raw.filings`` columns. Raises
    :class:`ValueError` when the accession is absent, appears more than once
    (the contract makes it unique, and two rows could imply two acceptance
    times) or carries no ``acceptance_ts``, so a section is never labelled with
    a guessed instant.
    """
    rows = filings.filter(pl.col("accession") == accession)
    if rows.height == 0:
        raise ValueError(f"accession {accession} is not in the filings frame")
    if rows.height > 1:
        raise ValueError(
            f"filings frame has {rows.height} rows for accession {accession}; "
            "it must be unique on accession"
        )
    row: dict[str, Any] = rows.row(0, named=True)
    if row["acceptance_ts"] is None:
        raise ValueError(f"accession {accession} has no acceptance_ts in the filings frame")
    return row


def _expected_items(items: object) -> list[str]:
    """Return the comma-separated item codes of a filing, in declared order.

    ``items`` is the raw ``raw.filings.items`` value (``"2.02,9.01"`` or
    ``None``). Codes are stripped, empty entries dropped and the order kept, so
    the segmenter checks the headings against what the filing says in the order
    the filing says it.
    """
    if not isinstance(items, str):
        return []
    return [code for code in (part.strip() for part in items.split(",")) if code]


def _sections(
    ref: discover.DocumentRef, html_text: str, expected_items: Sequence[str]
) -> list[segment.Section]:
    """Split a document into its stored sections (decisions A-31, A-40).

    The primary 8-K/8-K/A document is segmented on the filing's own item codes;
    an ``EX-99.1`` exhibit is never segmented and becomes one ``unsegmented``
    section, because an exhibit carries no items of its own.
    """
    if ref.doc_type == "primary":
        return segment.segment_items(html_text, expected_items)
    return [segment.Section(section=UNSEGMENTED, order=1, text=html_text.strip())]


def ingest_text(
    raw: RawCache,
    cik: str,
    accessions: Sequence[str],
    filings: pl.DataFrame,
) -> pl.DataFrame:
    """Extract the text of ``accessions`` into a ``raw.filings_text`` frame.

    ``raw`` is the cache (or an offline fixture tree) holding the filing indexes
    and documents of ``cik``; ``cik`` is the issuer's zero-padded CIK;
    ``accessions`` the filings to extract, processed in the order given;
    ``filings`` a frame with the ``raw.filings`` columns (at least ``cik``,
    ``accession``, ``acceptance_ts``, ``ts_imputed``, ``items`` and ``form``)
    covering those accessions and unique on ``accession``.

    For each accession the latest cached filing index (``raw.filing_index``,
    key = accession) is read with
    :func:`edgarpit.text.discover.exhibit_documents`, every referenced document
    (``raw.documents``, key = ``<accession>__<filename>``) is read and converted
    with :func:`edgarpit.text.clean.html_to_text`, and the text is split with
    :func:`edgarpit.text.segment.segment_items` on the item codes of the
    accession's ``items`` column (``"2.02,9.01"``), in the order the filing
    lists them. Per decision A-40 only the primary 8-K/8-K/A document is
    segmented; every ``EX-99.1`` exhibit becomes one ``section='unsegmented'``
    row. Documents whose cleaned text is blank contribute no rows, and neither
    does a document whose file name is not HTML or plain text (an ``EX-99.1``
    can be a PDF): its bytes stay in the raw cache as fetched evidence, but the
    HTML converter never runs on them.

    The result has one row per (document, section), valid under
    :class:`edgarpit.schemas.FilingsTextSchema` and sorted by
    ``(accession, document, section_order)`` (so it does not depend on the order
    of ``accessions`` or on the order the index page lists the documents).
    ``cik`` is the ``cik`` argument; ``acceptance_ts`` and ``ts_imputed`` are
    copied from the accession's ``filings`` row, ``document`` is the EDGAR file
    name, ``doc_type`` is ``primary`` or ``EX-99.1``, ``sha256`` is the section
    text's lowercase hex SHA-256 (of its UTF-8 bytes) and ``char_count`` its
    character length. Nothing else in ``filings`` (``period_end``, ``filed``,
    ``filing_date``) and nothing inside the documents' own dates influences the
    result, so a section is known exactly when its filing was accepted.

    An accession with no cached filing index page is skipped and counted: one
    ``INFO`` line names the number skipped and the first five accessions. An
    accession whose cached filing index page cannot be parsed (or names a
    document that cannot become a cache key), or whose index names a document
    that is not in the cache, is also skipped and counted: one ``WARNING``
    line names the number skipped and the first five accessions, and the
    filing contributes no rows rather than partial or wrong text.
    Returns an empty frame with the contract's columns when ``accessions`` is
    empty or no filing yields text. Raises :class:`ValueError` for an accession
    missing from ``filings``, carried more than once, or without an acceptance
    time, and for an index page that names another accession.

    Document bytes are decoded as UTF-8 with replacement, so a stray byte in a
    filing can neither raise nor stop the build.
    """
    if not accessions:
        return _frame([])

    rows: list[tuple[object, ...]] = []
    skipped: list[str] = []
    unparseable: list[str] = []
    incomplete: list[str] = []
    binary: list[str] = []
    for accession in accessions:
        filing = _filing_row(filings, accession)
        index_body = raw.latest("filing_index", cik, accession)
        if index_body is None:
            skipped.append(accession)
            continue
        try:
            keyed_references = [
                (ref, document_key(accession, ref.filename))
                for ref in discover.exhibit_documents(index_body.decode("utf-8", errors="replace"))
            ]
        except ValueError as error:
            unparseable.append(accession)
            LOGGER.warning(
                "[%s] skipped accession %s: cached filing index cannot be parsed: %s",
                cik,
                accession,
                error,
            )
            continue
        expected = _expected_items(filing["items"])
        filing_rows: list[tuple[object, ...]] = []
        filing_binary: list[str] = []
        missing_document: str | None = None
        for ref, key in keyed_references:
            if ref.accession != accession:
                raise ValueError(
                    f"filing index for {accession} lists a document of {ref.accession}"
                )
            if not _is_text_document(ref.filename):
                filing_binary.append(key)
                continue
            body = raw.latest("documents", cik, key)
            if body is None:
                missing_document = key
                break
            document_text = clean.html_to_text(body.decode("utf-8", errors="replace"))
            if not document_text.strip():
                LOGGER.debug("[%s] no text in document %s", cik, key)
                continue
            for section in _sections(ref, document_text, expected):
                digest = hashlib.sha256(section.text.encode("utf-8")).hexdigest()
                filing_rows.append(
                    (
                        cik,
                        accession,
                        filing["acceptance_ts"],
                        filing["ts_imputed"],
                        ref.filename,
                        ref.doc_type,
                        section.section,
                        section.order,
                        section.text,
                        digest,
                        len(section.text),
                    )
                )
        if missing_document is not None:
            incomplete.append(accession)
            LOGGER.warning(
                "[%s] skipped accession %s: no cached document %s",
                cik,
                accession,
                missing_document,
            )
            continue
        rows.extend(filing_rows)
        binary.extend(filing_binary)

    if skipped:
        LOGGER.info(
            "CIK %s: skipped %d accession(s) without a cached filing index (first five: %s)",
            cik,
            len(skipped),
            ", ".join(skipped[:5]),
        )
    if unparseable:
        LOGGER.warning(
            "CIK %s: skipped %d accession(s) whose cached filing index could not be parsed "
            "(first five: %s)",
            cik,
            len(unparseable),
            ", ".join(unparseable[:5]),
        )
    if incomplete:
        LOGGER.warning(
            "CIK %s: skipped %d accession(s) with a missing cached document (first five: %s)",
            cik,
            len(incomplete),
            ", ".join(incomplete[:5]),
        )
    if binary:
        LOGGER.info(
            "CIK %s: skipped %d document(s) that are not HTML or text (first five: %s)",
            cik,
            len(binary),
            ", ".join(binary[:5]),
        )
    frame = _frame(rows).sort(["accession", "document", "section_order"], maintain_order=True)
    FilingsTextSchema.validate(frame)
    LOGGER.info(
        "CIK %s: extracted %d text rows from %d filings", cik, frame.height, len(accessions)
    )
    return frame
