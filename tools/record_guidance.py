#!/usr/bin/env python3
"""Record LLM guidance responses into the committed fixture caches (decision A-46).

Two sets are recorded for the current ``PROMPT_VERSION``:

- ``--set reference``: the sampled press releases in
  ``tests/fixtures/guidance/sample.csv`` (one ``--split`` or all of them), into
  ``tests/fixtures/guidance/raw/``, which ``edgarpit eval-guidance --recorded``
  replays;
- ``--set issuers``: every ``EX-99.1`` press release of the fixture issuers in
  a database built offline (``--db``), into ``tests/fixtures/sec/raw/``, which
  the offline build replays.

A run is resumable. A document whose response is already stored is skipped
without a request, so a re-run only pays for what is missing. A response is
stored only when it is complete (finish reason ``stop``) and parses; a
truncated, malformed or timed-out one is reported and asked for again by the
next run. The run stops asking as soon as the endpoint refuses a request (HTTP
401, 402, 403 or 429): everything stored up to then is kept.

Files are stored uncompressed so diffs are reviewable, with a manifest row
each. The manifest URL is a placeholder, and a body naming the configured model
is refused, so no provider detail is committed.

Requests need the ``LLM_*`` settings, from the environment or ``--env-file``
(default ``.env``). Do not source that file in a shell: the shell strips the
quotes that the JSON value of ``LLM_EXTRA_HEADERS`` needs::

    uv run python tools/record_guidance.py --set reference --split dev --limit 1
    uv run python tools/record_guidance.py --set reference --split dev
    uv run edgarpit build --offline --fixtures tests/fixtures/sec --out /tmp/build
    uv run python tools/record_guidance.py --set issuers --db /tmp/build/edgarpit.duckdb

``--dry-run`` prints what is stored and missing without sending anything.
Exit codes: 0 when every selected document is stored, 1 when some are not.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import tempfile
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

import duckdb
import httpx

from edgarpit.config import Settings
from edgarpit.guidance import llm_extract
from edgarpit.guidance.llm_extract import DocContext, build_messages, extract_llm
from edgarpit.guidance.run import (
    doc_context,
    fiscal_year_end_month,
    fiscal_year_end_months_from_filings,
    press_releases_from_filings_text,
)
from edgarpit.llm.provider import LLMProvider, LLMProviderError, request_key
from edgarpit.rawcache import RawCache, utc_stamp

REPO_ROOT = Path(__file__).resolve().parents[1]
REFERENCE_ROOT = REPO_ROOT / "tests" / "fixtures" / "guidance"
ISSUERS_ROOT = REPO_ROOT / "tests" / "fixtures" / "sec"

PLACEHOLDER_URL = "https://llm.example/v1/chat/completions"
REFUSED_STATUSES = frozenset({401, 402, 403, 429})
REQUEST_SPACING_SECONDS = 1.0
RESPONSE_TIMEOUT_SECONDS = 300.0


@dataclass(frozen=True)
class Document:
    """One press release to record: its cleaned ``text`` and filing context."""

    text: str
    ctx: DocContext

    @property
    def name(self) -> str:
        return f"{self.ctx.accession}__{self.ctx.document}"

    @property
    def key(self) -> str:
        """Raw-cache key of this document's request for the current prompt."""
        return request_key(
            build_messages(self.text),
            accession=self.ctx.accession,
            extractor_version=llm_extract.PROMPT_VERSION,
        )


@dataclass
class RunSummary:
    """Counts from one run; token counts cover the responses stored by it."""

    documents: int = 0
    already_stored: int = 0
    recorded: int = 0
    requests: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    refused: bool = False
    failed: dict[str, str] = field(default_factory=dict)

    @property
    def missing(self) -> int:
        """Selected documents that still have no stored response."""
        return self.documents - self.already_stored - self.recorded


class RequestRefusedError(LLMProviderError):
    """The endpoint refused the request, so further requests are pointless."""


class RecordingTransport(httpx.BaseTransport):
    """Count requests, allow slow responses and surface refusals at once.

    The provider retries HTTP 429 and timeouts, which is right for a live run
    but spends an allowance that is already used up or pays twice for a slow
    response. Raising an :class:`LLMProviderError` here bypasses those retries.
    """

    def __init__(self, inner: httpx.BaseTransport) -> None:
        self._inner = inner
        self._lock = threading.Lock()
        self.requests = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        with self._lock:
            self.requests += 1
        request.extensions["timeout"] = httpx.Timeout(RESPONSE_TIMEOUT_SECONDS).as_dict()
        try:
            response = self._inner.handle_request(request)
        except httpx.ReadTimeout as error:
            raise LLMProviderError("no response before the timeout") from error
        if response.status_code in REFUSED_STATUSES:
            raise RequestRefusedError(f"request refused (HTTP {response.status_code})")
        return response


class SharedLimiter:
    """Space request starts by :data:`REQUEST_SPACING_SECONDS` across threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_at = 0.0

    def wait(self) -> None:
        with self._lock:
            slot = max(time.monotonic(), self._next_at)
            self._next_at = slot + REQUEST_SPACING_SECONDS
        time.sleep(max(0.0, slot - time.monotonic()))


def reference_documents(root: Path, split: str) -> list[Document]:
    """Load the sampled press releases of ``split`` (``dev``, ``test`` or ``all``)."""
    documents: list[Document] = []
    with (root / "sample.csv").open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            if split not in ("all", row["split"]):
                continue
            path = root / "docs" / f"{row['accession']}__{row['document']}.txt"
            ctx = DocContext(
                cik=row["cik"],
                accession=row["accession"],
                document=row["document"],
                acceptance_ts=datetime.fromisoformat(row["acceptance_ts"]),
                ts_imputed=False,
                fiscal_year_end_month=int(row["fiscal_year_end_month"]),
                document_date=date.fromisoformat(row["document_date"]),
            )
            documents.append(Document(text=path.read_text(encoding="utf-8"), ctx=ctx))
    return documents


def issuer_documents(db: Path) -> list[Document]:
    """Load every ``EX-99.1`` press release from the built database ``db``."""
    with duckdb.connect(str(db), read_only=True) as con:
        con.execute("SET TimeZone='UTC'")
        texts = con.execute("SELECT * FROM raw.filings_text").pl()
        filings = con.execute("SELECT * FROM raw.filings").pl()
    months = fiscal_year_end_months_from_filings(filings)
    return [
        Document(
            text=release.text,
            ctx=doc_context(release, fiscal_year_end_month(months, release.cik)),
        )
        for release in press_releases_from_filings_text(texts)
    ]


def _store(root: Path, document: Document, body: bytes) -> None:
    """Write ``body`` uncompressed under ``root`` and append its manifest row."""
    stamp = utc_stamp()
    relative = Path("raw", "llm", document.ctx.cik, document.key, f"{stamp}.json")
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("xb") as handle:
        handle.write(body)
    row = {
        "path": relative.as_posix(),
        "url": PLACEHOLDER_URL,
        "endpoint": "llm",
        "cik": document.ctx.cik,
        "sha256": hashlib.sha256(body).hexdigest(),
        "bytes": len(body),
        "fetched_at": stamp,
        "http_status": 200,
        "trimmed": False,
    }
    with (root / "raw" / "manifest.jsonl").open("a", encoding="utf-8") as manifest:
        manifest.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def _request(
    document: Document, settings: Settings, limiter: SharedLimiter, transport: httpx.BaseTransport
) -> bytes:
    """Ask for one document and return the body to store.

    The provider records into a throwaway cache, so a response that turns out
    to be unusable never reaches the fixtures. Raises
    :class:`LLMProviderError` for a provider failure and :class:`ValueError`
    for a response that must not be stored.
    """
    with tempfile.TemporaryDirectory(prefix="record-guidance-") as scratch:
        cache = RawCache(scratch)
        provider = LLMProvider(
            settings, cache=cache, mode="record", limiter=limiter, transport=transport
        )
        extract_llm(document.text, document.ctx, provider)
        body = cache.latest("llm", document.ctx.cik, document.key)
    if body is None:
        raise ValueError("the provider stored no response")
    finish_reason = json.loads(body)["finish_reason"]
    if finish_reason != "stop":
        raise ValueError(f"incomplete response (finish reason {finish_reason!r})")
    model = (settings.llm_model or "").rpartition("/")[2].lower()
    if model and model in body.decode("utf-8").lower():
        raise ValueError("the response names the configured model")
    return body


def record(
    documents: Sequence[Document],
    root: Path,
    settings: Settings,
    *,
    limit: int | None = None,
    workers: int = 1,
    transport: httpx.BaseTransport | None = None,
) -> RunSummary:
    """Record the missing responses of ``documents`` under the fixture ``root``.

    ``limit`` caps the number of documents asked for in this run, ``workers``
    is the number of requests in flight (starts stay at least one second
    apart) and ``transport`` replaces the network in tests. Returns the counts
    of the run; failures are listed by document name and never stored.
    """
    cache = RawCache(root)
    missing = [doc for doc in documents if cache.latest("llm", doc.ctx.cik, doc.key) is None]
    summary = RunSummary(documents=len(documents), already_stored=len(documents) - len(missing))
    counting = RecordingTransport(transport or httpx.HTTPTransport())
    limiter = SharedLimiter()
    lock = threading.Lock()
    refused = threading.Event()

    def process(document: Document) -> None:
        if refused.is_set():
            return
        try:
            body = _request(document, settings, limiter, counting)
        except (LLMProviderError, ValueError) as error:
            if isinstance(error, RequestRefusedError):
                refused.set()
            with lock:
                summary.failed[document.name] = str(error)
            return
        stored = json.loads(body)
        with lock:
            _store(root, document, body)
            summary.recorded += 1
            summary.prompt_tokens += stored["prompt_tokens"]
            summary.completion_tokens += stored["completion_tokens"]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(process, missing if limit is None else missing[:limit]))
    summary.requests = counting.requests
    summary.refused = refused.is_set()
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    """Run the recorder; see the module docstring for the arguments."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--set", dest="which", choices=["reference", "issuers"], required=True)
    parser.add_argument("--split", choices=["dev", "test", "all"], default="dev")
    parser.add_argument("--db", type=Path, help="offline build for --set issuers")
    parser.add_argument("--limit", type=int, help="ask for at most this many documents")
    parser.add_argument("--workers", type=int, default=4, help="requests in flight")
    parser.add_argument("--env-file", type=Path, default=Path(".env"), help="settings file")
    parser.add_argument("--dry-run", action="store_true", help="send nothing")
    args = parser.parse_args(argv)
    if args.which == "issuers" and args.db is None:
        parser.error("--set issuers needs --db")
    if args.which == "reference":
        root, documents = REFERENCE_ROOT, reference_documents(REFERENCE_ROOT, args.split)
    else:
        root, documents = ISSUERS_ROOT, issuer_documents(args.db)
    summary = record(
        documents,
        root,
        Settings(_env_file=args.env_file),
        limit=0 if args.dry_run else args.limit,
        workers=args.workers,
    )
    print(
        f"{llm_extract.PROMPT_VERSION}: {summary.documents} documents, "
        f"{summary.already_stored} already stored, {summary.recorded} recorded, "
        f"{summary.missing} missing; {summary.requests} requests, "
        f"{summary.prompt_tokens}+{summary.completion_tokens} tokens"
    )
    for name, reason in sorted(summary.failed.items()):
        print(f"not stored: {name}: {reason}")
    if summary.refused:
        print("the endpoint refused a request; run again later to resume")
    return 1 if summary.missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
