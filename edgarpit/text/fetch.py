"""Fetch the 8-K documents of selected filings into the raw cache (decisions A-30, A-37).

``fetch-text`` reads the 8-K filings whose items a user asks for from the built
database, then stores each filing's ``-index-headers.html`` page and every
document the page names for the text table — the primary 8-K/8-K/A document and
each ``EX-99.1`` exhibit (decision A-40) — in the raw cache under ``--data``.
Filing indexes and documents are immutable, so a key that is already cached is
never requested again (decision A-30); a second run over the same cache makes
no HTTP request for the keys it holds. A key that answered 404 has an absent
cache row (decision A-52), so later runs skip it and count it as
``known_missing`` instead of asking again; ``recheck_absent`` re-requests those
keys, and a 200 supersedes the absent row. The pre-2014 filings have no
``-index-headers.html`` at all and account for almost all of the absences.

The fetch only fetches: ``raw.filings_text`` is built later by
:func:`edgarpit.text.ingest.ingest_text` from the cache (decision A-37), which
keeps the database a pure function of the raw cache.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import duckdb

from edgarpit.config import Settings
from edgarpit.rawcache import CacheStatus, RawCache, document_key
from edgarpit.sec_client import (
    SecAccessDenied,
    SecClient,
    SecClientError,
    SecNotFound,
    document_url,
    failures_are_systemic,
    filing_index_url,
)
from edgarpit.text import discover

LOGGER = logging.getLogger("edgarpit.text.fetch")

_EVENT_FORMS = ("8-K", "8-K/A")


@dataclass(frozen=True)
class TextFetchFailure:
    """One filing index page or document that could not be used this run.

    ``accession`` is the filing's accession number; ``key`` is the accession
    for a filing index page or ``<accession>__<filename>`` for a document; and
    ``reason`` is a one-line cause (a parse error or a final server/transport
    error after retries).
    """

    accession: str
    key: str
    reason: str


@dataclass(frozen=True)
class TextFetchReport:
    """What one ``fetch-text`` run did.

    ``filings`` is the number of filings selected from the database (before any
    failure); ``indexes_fetched`` and ``documents_fetched`` are the filing index
    pages and documents stored this run; ``already_cached`` counts the index
    pages and documents that were not requested because the cache already held
    them; ``failed`` lists, in encounter order, the accession of a filing whose
    index page answered 404 this run and the ``<accession>__<filename>`` key of
    a document that did, and ``known_missing`` counts the index pages and
    documents skipped this run because their newest cache row is absent
    (decision A-52). ``unusable`` lists, in encounter order, every index page
    or document that could not be used this run (a parse error or a final
    server error after retries), and ``attempted`` is the number of selected
    filings processed this run (selected filings skipped as known missing are
    not attempted). Neither a failed index nor a failed document stops the
    run; :attr:`ok` applies the documented 5% systemic-failure rule.
    """

    filings: int
    indexes_fetched: int
    documents_fetched: int
    already_cached: int
    failed: tuple[str, ...]
    known_missing: int = 0
    unusable: tuple[TextFetchFailure, ...] = ()
    attempted: int = 0

    @property
    def unusable_filings(self) -> int:
        """Number of distinct filings with at least one unusable index or document."""
        return len({failure.accession for failure in self.unusable})

    @property
    def systemic(self) -> bool:
        """True when unusable filings exceed the documented 5% tolerated share."""
        return failures_are_systemic(self.unusable_filings, self.attempted)

    @property
    def ok(self) -> bool:
        """True when the run succeeded under the documented failure rule."""
        return not self.systemic


def select_text_accessions(
    db: Path, items: Sequence[str], *, limit: int | None = None
) -> list[tuple[str, str]]:
    """Return the ``(cik, accession)`` of 8-K/8-K/A filings carrying ``items``.

    ``db`` is a built database with ``raw.events_8k``; ``items`` the item codes
    to select (``["2.02"]``); a filing is selected when any of its item codes is
    in ``items``. The result is ordered by the filing's ``acceptance_ts`` then
    ``accession``, so the same database always yields the same order, and holds
    each filing once even when several of its items match. ``limit`` keeps only
    the first ``limit`` filings (``0`` selects none, ``None`` keeps all).

    Returns an empty list for empty ``items``. Raises :class:`ValueError` for a
    negative ``limit`` or a database without ``raw.events_8k``, and
    :class:`FileNotFoundError` when there is no database at ``db``. The
    database is opened read-only, so the selection cannot change it.
    """
    if limit is not None and limit < 0:
        raise ValueError(f"limit must be zero or positive, got {limit}")
    wanted = sorted({item.strip() for item in items if item.strip()})
    if not wanted or limit == 0:
        return []
    path = Path(db)
    if not path.is_file():
        raise FileNotFoundError(f"no database at {path}")
    con = duckdb.connect(str(path), read_only=True)
    try:
        forms = ", ".join("?" for _ in _EVENT_FORMS)
        item_slots = ", ".join("?" for _ in wanted)
        statement = (
            "SELECT DISTINCT cik, accession, acceptance_ts FROM raw.events_8k "
            f"WHERE form IN ({forms}) AND item_code IN ({item_slots}) "
            "ORDER BY acceptance_ts, accession"
        )
        try:
            rows = con.execute(statement, [*_EVENT_FORMS, *wanted]).fetchall()
        except duckdb.CatalogException as error:
            raise ValueError(
                f"database {path} has no raw.events_8k table; run `edgarpit build` first"
            ) from error
    finally:
        con.close()
    selected: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for cik, accession, _acceptance_ts in rows:
        pair = (str(cik), str(accession))
        if pair not in seen:
            seen.add(pair)
            selected.append(pair)
    return selected if limit is None else selected[:limit]


def fetch_text_documents(
    db: Path,
    data_dir: Path,
    items: Sequence[str],
    *,
    limit: int | None = None,
    client: SecClient | None = None,
    recheck_absent: bool = False,
) -> TextFetchReport:
    """Fetch the filing index and text documents of the selected 8-Ks.

    ``db`` is a built database with ``raw.events_8k``; ``data_dir`` the raw
    cache root to write into when no ``client`` is given; ``items`` the 8-K item
    codes whose filings should be fetched (see
    :func:`select_text_accessions`); ``limit`` caps the number of filings.

    For each selected filing the ``-index-headers.html`` page is stored (unless
    already cached) and then every document
    :func:`edgarpit.text.discover.exhibit_documents` names from it — the primary
    8-K/8-K/A document and each ``EX-99.1`` exhibit — through the same
    :class:`~edgarpit.sec_client.SecClient`, so the run shares one rate limiter
    and the cache's immutability rules (decision A-30). A cached index page is
    read from the cache and its documents checked from there, so a warm cache
    makes no request at all; neither an index page nor a document is ever
    re-fetched. A key whose newest cache row is absent (a recorded 404, decision
    A-52) is skipped and counted in ``known_missing``; ``recheck_absent``
    requests those keys again, storing a 200 over the absence or a fresh absent
    row on a second 404.

    ``client`` must be constructed with ``cache=RawCache(data_dir)`` (the bytes
    are written by the client); when it is ``None`` one is built from
    :class:`edgarpit.config.Settings` over ``data_dir`` and closed before
    returning, which needs ``SEC_USER_AGENT`` only when a request is actually
    made. Returns a :class:`TextFetchReport`. A 404 on a filing index or a
    document is recorded in ``failed`` and the run continues (the client also
    records it as an absent cache row). An index page or document that cannot
    be used — a parse error or a final server or transport error after retries
    — is recorded in ``unusable`` with its accession and reason and the run
    continues; HTTP 403 blocked access still propagates because it is always
    systemic. The run is a failure only when :attr:`TextFetchReport.systemic` is
    true (more than 5% of filings attempted have unusable pages or documents).
    Raises :class:`ValueError` for a client without a cache and the errors of
    :func:`select_text_accessions` for the database.
    """
    selected = select_text_accessions(db, items, limit=limit)
    if not selected:
        return TextFetchReport(0, 0, 0, 0, ())
    owned_client = client is None
    if client is None:
        client = SecClient(Settings(), cache=RawCache(data_dir))
    try:
        cache = client.cache
        if cache is None:
            raise ValueError(
                "the SecClient passed to fetch_text_documents has no raw cache; "
                "construct it with cache=RawCache(data_dir)"
            )
        indexes_fetched = 0
        documents_fetched = 0
        already_cached = 0
        known_missing = 0
        attempted = 0
        failed: list[str] = []
        unusable: list[TextFetchFailure] = []
        for cik, accession in selected:
            status = cache.latest_status("filing_index", cik, accession)
            if status is CacheStatus.ABSENT and not recheck_absent:
                known_missing += 1
                continue
            attempted += 1
            cached_index = (
                cache.latest("filing_index", cik, accession)
                if status is CacheStatus.PRESENT
                else None
            )
            if cached_index is not None:
                index_text = cached_index.decode("utf-8", errors="replace")
                already_cached += 1
            else:
                try:
                    index_text = client.get_text(filing_index_url(cik, accession))
                except SecNotFound:
                    failed.append(accession)
                    LOGGER.warning("[%s] filing index not found: %s", cik, accession)
                    continue
                except SecAccessDenied:
                    raise
                except SecClientError as error:
                    reason = f"index page: {error}"
                    unusable.append(
                        TextFetchFailure(accession=accession, key=accession, reason=reason)
                    )
                    LOGGER.warning("[%s] unusable filing index %s: %s", cik, accession, reason)
                    continue
                indexes_fetched += 1
            try:
                keyed_refs: list[tuple[discover.DocumentRef, str]] = [
                    (ref, document_key(accession, ref.filename))
                    for ref in discover.exhibit_documents(index_text)
                ]
            except ValueError as error:
                reason = f"index page: {error}"
                unusable.append(TextFetchFailure(accession=accession, key=accession, reason=reason))
                LOGGER.warning("[%s] unusable filing index %s: %s", cik, accession, reason)
                continue
            for ref, key in keyed_refs:
                status = cache.latest_status("documents", cik, key)
                if status is CacheStatus.ABSENT and not recheck_absent:
                    known_missing += 1
                    continue
                if status is CacheStatus.PRESENT:
                    already_cached += 1
                    continue
                try:
                    client.get_text(document_url(cik, accession, ref.filename))
                except SecNotFound:
                    failed.append(key)
                    LOGGER.warning("[%s] document not found: %s", cik, key)
                    continue
                except SecAccessDenied:
                    raise
                except (SecClientError, ValueError) as error:
                    reason = f"document {ref.filename}: {error}"
                    unusable.append(TextFetchFailure(accession=accession, key=key, reason=reason))
                    LOGGER.warning("[%s] unusable document %s: %s", cik, key, reason)
                    continue
                documents_fetched += 1
        report = TextFetchReport(
            filings=len(selected),
            indexes_fetched=indexes_fetched,
            documents_fetched=documents_fetched,
            already_cached=already_cached,
            failed=tuple(failed),
            known_missing=known_missing,
            unusable=tuple(unusable),
            attempted=attempted,
        )
        LOGGER.info(
            "fetch-text: %d filings (%d attempted), %d indexes and %d documents fetched, "
            "%d already cached, %d known missing, %d not found, %d unusable",
            report.filings,
            report.attempted,
            report.indexes_fetched,
            report.documents_fetched,
            report.already_cached,
            report.known_missing,
            len(report.failed),
            len(report.unusable),
        )
        return report
    finally:
        if owned_client:
            client.close()
