"""Run guidance extraction over the press releases stored in a database (A-50).

``extract_guidance`` is the body of ``edgarpit extract-guidance``: it selects
``EX-99.1`` documents of Item 2.02 filings from the database, builds a
:class:`~edgarpit.guidance.llm_extract.DocContext` per document and, for the
LLM source, calls the provider in the requested mode (recording responses into
the raw cache under ``data_dir``). The regex source is a dry run reporting the
counts its deterministic baseline would produce at build time; regular builds
derive both sources from the raw cache and the stored text.

The module also holds the shared press-release selection and fiscal-calendar
helpers used by :func:`edgarpit.load.build_from_raw`: the issuer's fiscal
year-end month is the modal calendar month of ``report_date`` over its annual
filings (forms ``10-K``, ``40-F`` and ``20-F``; ties go to the latest filing
then the earlier month), and a document's date is its filing's acceptance date
in ``America/New_York``.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import duckdb
import polars as pl
from pandera.errors import SchemaError

from edgarpit.config import Settings
from edgarpit.guidance import llm_extract, regex_extract
from edgarpit.guidance.llm_extract import DocContext
from edgarpit.llm.provider import (
    LLMAllowanceExhaustedError,
    LLMProvider,
    LLMProviderError,
    ProviderMode,
    request_key,
)
from edgarpit.rawcache import RawCache

_NEW_YORK = ZoneInfo("America/New_York")
_ANNUAL_FORMS = ("10-K", "40-F", "20-F")
_FALLBACK_FISCAL_YEAR_END_MONTH = 12
_ACCESSION_RE = r"^\d{10}-\d{2}-\d{6}$"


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


@dataclass(frozen=True)
class PressRelease:
    """One ``EX-99.1`` document selected for guidance extraction.

    ``cik`` is the zero-padded issuer CIK, ``accession`` and ``document``
    identify the filing and its ``EX-99.1`` file name, ``acceptance_ts`` is
    the filing's timezone-aware UTC acceptance time (the only thing that
    decides when guidance is known), ``ts_imputed`` its imputed flag and
    ``text`` the cleaned document text (multiple sections joined with a blank
    line in ``section_order``).
    """

    cik: str
    accession: str
    document: str
    acceptance_ts: datetime
    ts_imputed: bool
    text: str


def _group_release_rows(
    rows: Iterable[tuple[object, object, object, object, object, object, object]],
) -> list[PressRelease]:
    """Group ordered ``(cik, accession, document, acceptance_ts, ts_imputed,
    section_order, text)`` rows into one :class:`PressRelease` per document.

    Rows for one document are joined with a blank line in the order given;
    ``acceptance_ts`` and ``ts_imputed`` come from the document's first row.
    A naive or missing acceptance timestamp raises :class:`ValueError`.
    """
    order: list[tuple[str, str, str]] = []
    meta: dict[tuple[str, str, str], tuple[datetime, bool]] = {}
    texts: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for row in rows:
        cik = str(row[0])
        accession = str(row[1])
        document = str(row[2])
        acceptance = row[3]
        if not isinstance(acceptance, datetime) or acceptance.tzinfo is None:
            raise ValueError(
                f"acceptance_ts for {accession} {document} must be timezone-aware; "
                f"got {acceptance!r}"
            )
        if acceptance.utcoffset() is None:
            raise ValueError(
                f"acceptance_ts for {accession} {document} must be timezone-aware; "
                f"got {acceptance!r}"
            )
        accepted_utc = acceptance.astimezone(UTC)
        key = (cik, accession, document)
        if key not in meta:
            order.append(key)
            meta[key] = (accepted_utc, bool(row[4]))
        texts[key].append(str(row[6]))
    return [
        PressRelease(
            cik=cik,
            accession=accession,
            document=document,
            acceptance_ts=meta[(cik, accession, document)][0],
            ts_imputed=meta[(cik, accession, document)][1],
            text="\n\n".join(texts[(cik, accession, document)]),
        )
        for cik, accession, document in order
    ]


def press_releases_from_filings_text(frame: pl.DataFrame) -> list[PressRelease]:
    """Return every ``EX-99.1`` document in a ``filings_text`` frame.

    ``frame`` is a Polars frame with the ``raw.filings_text`` contract columns
    (``cik``, ``accession``, ``acceptance_ts``, ``ts_imputed``, ``document``,
    ``doc_type``, ``section``, ``section_order``, ``text``). Only rows with
    ``doc_type = 'EX-99.1'`` are kept, grouped by ``(cik, accession,
    document)`` and ordered by acceptance time, accession, document and
    ``section_order``; sections of one document are joined with a blank line.
    Returns an empty list for an empty or absent frame. Raises
    :class:`ValueError` for a missing required column or a naive timestamp.
    """
    required = {
        "cik",
        "accession",
        "acceptance_ts",
        "ts_imputed",
        "document",
        "doc_type",
        "section",
        "section_order",
        "text",
    }
    if frame.height == 0:
        return []
    missing = sorted(required - set(frame.columns))
    if missing:
        raise ValueError(f"filings_text frame is missing columns: {', '.join(missing)}")
    selected = frame.filter(pl.col("doc_type") == "EX-99.1").sort(
        "acceptance_ts", "accession", "document", "section_order", "section"
    )
    rows = (
        (
            row["cik"],
            row["accession"],
            row["document"],
            row["acceptance_ts"],
            row["ts_imputed"],
            row["section_order"],
            row["text"],
        )
        for row in selected.iter_rows(named=True)
    )
    return _group_release_rows(rows)


def _fiscal_year_end_months_from_rows(
    rows: Iterable[tuple[object, ...]],
) -> dict[str, int]:
    """Return the fiscal year-end month per CIK from filing metadata rows.

    ``rows`` yields ``(cik, form, report_date, filing_date)``. The month is the
    modal calendar month of ``report_date`` over annual filings (forms ``10-K``,
    ``40-F`` and ``20-F``, report date present); ties go to the month of the
    latest ``filing_date`` and then the earlier month.
    """
    counts: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    latest: dict[str, dict[int, date]] = defaultdict(dict)
    for raw_cik, raw_form, raw_report_date, raw_filing_date in rows:
        cik = str(raw_cik)
        form = str(raw_form)
        if form not in _ANNUAL_FORMS or not isinstance(raw_report_date, date):
            continue
        month = raw_report_date.month
        counts[cik][month] += 1
        filing_date = raw_filing_date if isinstance(raw_filing_date, date) else date.min
        previous = latest[cik].get(month)
        if previous is None or filing_date > previous:
            latest[cik][month] = filing_date
    months: dict[str, int] = {}
    for cik in sorted(counts):
        month, _count = max(
            counts[cik].items(),
            key=lambda item: (item[1], latest[cik][item[0]].toordinal(), -item[0]),
        )
        months[cik] = month
    return months


def fiscal_year_end_months_from_filings(frame: pl.DataFrame) -> dict[str, int]:
    """Return the fiscal year-end month (1-12) of each issuer in ``filings``.

    ``frame`` is a Polars frame with the ``raw.filings`` columns ``cik``,
    ``form``, ``report_date`` and ``filing_date``. The month is the modal
    calendar month of ``report_date`` over the issuer's annual filings (forms
    ``10-K``, ``40-F`` and ``20-F`` with a report date); ties go to the month
    of the issuer's most recent annual filing and then the earlier month.
    Issuers without such a filing are absent from the result (callers fall
    back to December). Returns an empty mapping for an empty frame or one
    without those columns; rows whose report date is not a date are ignored.
    """
    columns = {"cik", "form", "report_date", "filing_date"}
    if frame.height == 0 or not columns <= set(frame.columns):
        return {}
    rows = (
        (row["cik"], row["form"], row["report_date"], row["filing_date"])
        for row in frame.select("cik", "form", "report_date", "filing_date").iter_rows(named=True)
    )
    return _fiscal_year_end_months_from_rows(rows)


def fiscal_year_end_month(months: dict[str, int], cik: str) -> int:
    """Return ``months[cik]``, or December when the issuer has no annual filing."""
    return months.get(cik, _FALLBACK_FISCAL_YEAR_END_MONTH)


def document_date(acceptance_ts: datetime) -> date:
    """Return the acceptance date of ``acceptance_ts`` in ``America/New_York``.

    ``acceptance_ts`` must be timezone-aware (a naive datetime raises
    :class:`ValueError`); the returned date is the calendar date a press
    release carries when it was accepted.
    """
    if acceptance_ts.tzinfo is None or acceptance_ts.utcoffset() is None:
        raise ValueError(f"acceptance_ts must be timezone-aware; got {acceptance_ts!r}")
    return acceptance_ts.astimezone(_NEW_YORK).date()


def doc_context(release: PressRelease, fiscal_year_end_month: int) -> DocContext:
    """Build the :class:`DocContext` for ``release``.

    ``fiscal_year_end_month`` is the issuer's fiscal year-end month (1-12); it
    is passed to :func:`edgarpit.guidance.normalize.parse_period` and must be
    in that range or :class:`ValueError` is raised. ``document_date`` is the
    filing's acceptance date in America/New_York (see :func:`document_date`).
    """
    if (
        isinstance(fiscal_year_end_month, bool)
        or not isinstance(fiscal_year_end_month, int)
        or not 1 <= fiscal_year_end_month <= 12
    ):
        raise ValueError(f"fiscal_year_end_month must be in 1..12; got {fiscal_year_end_month!r}")
    return DocContext(
        cik=release.cik,
        accession=release.accession,
        document=release.document,
        acceptance_ts=release.acceptance_ts.astimezone(UTC),
        ts_imputed=release.ts_imputed,
        fiscal_year_end_month=fiscal_year_end_month,
        document_date=document_date(release.acceptance_ts),
    )


def _read_guidance_releases(
    con: duckdb.DuckDBPyConnection,
    *,
    since: date | None,
    limit: int | None,
    accessions: Sequence[str] | None,
) -> list[PressRelease]:
    """Query ``main.filings_text`` for EX-99.1 documents of Item 2.02 filings."""
    clauses = [
        "ft.doc_type = 'EX-99.1'",
        "EXISTS ("
        "SELECT 1 FROM main.events_8k ev "
        "WHERE ev.accession = ft.accession AND ev.item_code = '2.02'"
        ")",
    ]
    params: list[Any] = []
    if since is not None:
        clauses.append("ft.acceptance_ts >= ?")
        params.append(datetime(since.year, since.month, since.day, tzinfo=UTC))
    if accessions is not None:
        placeholders = ", ".join("?" for _ in accessions)
        clauses.append(f"ft.accession IN ({placeholders})")
        params.extend(accessions)
    limit_clause = " LIMIT ?" if limit is not None else ""
    if limit is not None:
        params.append(limit)
    where = " AND ".join(clauses)
    query = f"""
        WITH docs AS (
            SELECT ft.cik, ft.accession, ft.document,
                   min(ft.acceptance_ts) AS first_acceptance
            FROM main.filings_text AS ft
            WHERE {where}
            GROUP BY ft.cik, ft.accession, ft.document
            ORDER BY first_acceptance ASC, ft.accession ASC, ft.document ASC
            {limit_clause}
        )
        SELECT ft.cik, ft.accession, ft.document, ft.acceptance_ts, ft.ts_imputed,
               ft.section_order, ft.text
        FROM main.filings_text AS ft
        INNER JOIN docs AS d
            ON d.cik = ft.cik AND d.accession = ft.accession AND d.document = ft.document
        WHERE ft.doc_type = 'EX-99.1'
        ORDER BY d.first_acceptance ASC, ft.accession ASC, ft.document ASC,
                 ft.section_order ASC, ft.section ASC
    """
    try:
        rows = con.execute(query, params).fetchall()
    except duckdb.Error as error:
        raise ValueError(f"cannot select guidance press releases: {error}") from error
    return _group_release_rows(tuple(row) for row in rows)


def _read_fiscal_months(con: duckdb.DuckDBPyConnection) -> dict[str, int]:
    """Read annual filing metadata for the fiscal-calendar helper, if present.

    ``raw.filings`` is authoritative and present in every built database;
    ``main.filings`` (the dbt model with the same filing rows plus ``ticker``)
    is accepted as a fallback for databases assembled by tests.
    """
    rows: list[tuple[object, ...]] | None = None
    for table in ("raw.filings", "main.filings"):
        try:
            rows = con.execute(
                f"SELECT cik, form, report_date, filing_date FROM {table} "
                "WHERE form IN ('10-K', '40-F', '20-F') AND report_date IS NOT NULL"
            ).fetchall()
        except duckdb.Error:
            continue
        break
    if rows is None:
        return {}
    return _fiscal_year_end_months_from_rows(tuple(row) for row in rows)


def _require_tables(con: duckdb.DuckDBPyConnection) -> None:
    """Raise :class:`ValueError` when the read tables are absent."""
    for schema, table in (("main", "filings_text"), ("main", "events_8k")):
        found = con.execute(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = ? AND table_name = ? LIMIT 1",
            [schema, table],
        ).fetchone()
        if found is None:
            raise ValueError(f"database has no {schema}.{table} table")


def _validate_arguments(
    source: str,
    mode: str,
    since: date | None,
    limit: int | None,
    accessions: Sequence[str] | None,
) -> tuple[str, ...] | None:
    """Validate ``extract_guidance`` arguments and return normalised accessions."""
    if source not in ("llm", "regex"):
        raise ValueError(f"source must be 'llm' or 'regex'; got {source!r}")
    if mode not in ("recorded", "record", "live"):
        raise ValueError(f"mode must be 'recorded', 'record' or 'live'; got {mode!r}")
    if limit is not None and limit < 0:
        raise ValueError(f"limit must be zero or positive; got {limit!r}")
    if since is not None and not isinstance(since, date):
        raise ValueError(f"since must be a date; got {since!r}")
    if accessions is None:
        return None
    normalised: list[str] = []
    pattern = re.compile(_ACCESSION_RE)
    for accession in accessions:
        if not isinstance(accession, str) or not pattern.fullmatch(accession):
            raise ValueError(f"invalid accession {accession!r}")
        normalised.append(accession)
    return tuple(normalised)


def _is_before_request(error: LLMProviderError) -> bool:
    """True when ``error`` happened while validating settings, before any HTTP call."""
    message = str(error)
    return message.startswith("LLM provider is missing required setting") or (
        "LLM_BASE_URL must be an http or https URL" in message
    )


def _extract_llm_report(
    releases: list[PressRelease],
    contexts: list[DocContext],
    data_dir: Path,
    *,
    mode: ProviderMode,
) -> ExtractRunReport:
    """Run the LLM source over the selected releases and count the outcomes.

    One request key per document is computed from the current
    ``llm_extract.PROMPT_VERSION`` and its messages. A document whose key is
    already in the raw cache counts as cached, whether it succeeds or fails;
    a non-cached document in ``record`` or ``live`` mode counts one request
    once a provider request is attempted. Provider errors before any HTTP call
    (missing or invalid live settings) do not count as requests. Provider,
    parse and schema failures count in ``failures`` and processing continues
    with the next document, except that a used-up allowance
    (:class:`LLMAllowanceExhaustedError`) stops the run immediately with a
    message carrying the counts so far and the cache intact for a rerun.
    """
    cache = RawCache(data_dir)
    try:
        provider = LLMProvider(Settings(), cache=cache, mode=mode)
    except ValueError as error:
        raise ValueError(str(error)) from error
    documents = len(releases)
    requests = 0
    cached = 0
    recorded = 0
    items = 0
    dropped = 0
    failures = 0
    for processed, (release, ctx) in enumerate(zip(releases, contexts, strict=True), start=1):
        messages = llm_extract.build_messages(release.text)
        key = request_key(
            messages,
            accession=release.accession,
            extractor_version=llm_extract.PROMPT_VERSION,
        )
        cached_before = cache.latest("llm", release.cik, key) is not None
        if cached_before:
            cached += 1
        planned_request = mode != "recorded" and not cached_before
        if planned_request:
            requests += 1
        try:
            _frame, stats = llm_extract.extract_llm(release.text, ctx, provider)
        except LLMAllowanceExhaustedError as error:
            failures += 1
            raise LLMAllowanceExhaustedError(
                f"{error}; stopped at document {processed} of {documents} "
                f"({recorded} recorded, {cached} cached, {items} items, {failures} failures); "
                "the cache keeps the responses recorded so far and a rerun resumes"
            ) from None
        except LLMProviderError as error:
            if planned_request and _is_before_request(error):
                requests -= 1
            failures += 1
            continue
        except (ValueError, SchemaError):
            failures += 1
            if planned_request:
                recorded += 1
            continue
        if planned_request:
            recorded += 1
        items += stats.items
        dropped += stats.dropped_no_evidence + stats.dropped_invalid
    return ExtractRunReport(
        documents=documents,
        requests=requests,
        cached=cached,
        items=items,
        dropped=dropped,
        failures=failures,
    )


def _extract_regex_report(
    releases: list[PressRelease], contexts: list[DocContext]
) -> ExtractRunReport:
    """Run the regex source dry run over the selected releases."""
    documents = len(releases)
    items = 0
    failures = 0
    for release, ctx in zip(releases, contexts, strict=True):
        try:
            frame = regex_extract.extract_regex(release.text, ctx)
        except (ValueError, SchemaError):
            failures += 1
            continue
        items += frame.height
    return ExtractRunReport(documents=documents, items=items, failures=failures)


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
    item 2.02; each document's text is its sections joined with a blank line
    in ``section_order``; documents are ordered by acceptance time, accession
    and document. ``data_dir`` is the raw-cache root whose ``llm`` endpoint the
    provider reads or records into. ``source`` is ``llm`` or ``regex``. For
    ``llm``, ``mode`` is the provider mode (``recorded`` default, ``record`` or
    ``live``); ``since`` keeps filings accepted on or after that UTC date,
    ``limit`` caps the number of documents processed and ``accessions``
    restricts the run to those filing accessions when given (an empty sequence
    selects no documents). The regex source makes no provider requests and
    reports the counts of its deterministic baseline (its rows are derived at
    build time, not stored by this command).

    Every document's :class:`DocContext` uses the issuer's fiscal year-end
    month (modal ``report_date`` month over annual filings, December when none)
    and the filing's acceptance date in America/New_York as the document date.
    For ``llm``, a document with a cached response for the current prompt key
    increments ``cached`` without a request; an absent response in ``record``
    or ``live`` mode is sent to the provider; provider, parse and schema errors
    are counted in ``failures`` for that document and processing continues.
    A used-up allowance (:class:`LLMAllowanceExhaustedError` in ``record`` or
    ``live`` mode) stops the run at that document and raises it with a message
    carrying the counts so far, leaving the recorded responses in the cache for
    a rerun. Returns an :class:`ExtractRunReport`. Raises :class:`ValueError`
    for a malformed argument, an invalid accession or a database missing the
    read tables; raises ``duckdb.Error`` only for an unreadable database
    connection.
    """
    validated_source = source
    validated_mode = mode
    validated_accessions = _validate_arguments(
        validated_source, validated_mode, since, limit, accessions
    )
    if validated_accessions is not None and not validated_accessions:
        return ExtractRunReport()
    con = duckdb.connect(str(db), read_only=True)
    try:
        con.execute("SET TimeZone='UTC'")
        _require_tables(con)
        releases = _read_guidance_releases(
            con,
            since=since,
            limit=limit,
            accessions=validated_accessions,
        )
        months = _read_fiscal_months(con)
    finally:
        con.close()
    if not releases:
        return ExtractRunReport()
    contexts = [
        doc_context(release, fiscal_year_end_month(months, release.cik)) for release in releases
    ]
    if validated_source == "regex":
        return _extract_regex_report(releases, contexts)
    return _extract_llm_report(releases, contexts, Path(data_dir), mode=validated_mode)
