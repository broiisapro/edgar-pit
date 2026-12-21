"""Immutable raw cache for SEC and Bank of Canada responses (decisions A-4, A-30).

Layout under ``root``::

    raw/submissions/<cik10>/<fetched_at>.json.zst
    raw/submissions_page/<cik10>/<page-stem>/<fetched_at>.json.zst
    raw/companyfacts/<cik10>/<fetched_at>.json.zst
    raw/headers/<cik10>/<accession>/<fetched_at>.hdr.sgml.zst
    raw/company_tickers/_/<fetched_at>.json.zst
    raw/filing_index/<cik10>/<accession>/<fetched_at>.html.zst
    raw/documents/<cik10>/<accession>__<filename>/<fetched_at>.<ext>.zst
    raw/fx/_/<series>/<fetched_at>.json.zst
    raw/frames/_/<taxonomy>__<tag>__<unit>__<period>/<fetched_at>.json.zst
    raw/companyconcept/<cik10>/<taxonomy>__<tag>/<fetched_at>.json.zst
    raw/llm/<cik10>/<accession>__<request-sha12>/<fetched_at>.json.zst
    raw/manifest.jsonl

``<fetched_at>`` is UTC ``YYYYMMDDTHHMMSSffffffZ`` (microseconds).  Bodies are
stored zstd-compressed; a file is written to a temp name and linked into place
with an exclusive create, so an existing path is never overwritten.  Every
write appends a manifest row with the SHA-256 and size of the *uncompressed*
body.  Readers take the latest ``<fetched_at>`` per key and accept compressed
(``.zst``) and plain files, which is how the uncompressed fixture tree under
``tests/fixtures/sec`` is served as an offline cache.

A ``documents`` key is ``<accession>__<filename>`` and the stored file keeps the
document's own extension (``.htm``, ``.html``, ``.txt``), so the reader can tell
a filing's documents apart without opening them. ``fx`` keys are Valet series
ids (``FXUSDCAD``) and live in the global ``_`` slot, like ``company_tickers``.
``frames`` are global XBRL snapshots keyed
``<taxonomy>__<tag>__<unit>__<period>``; ``companyconcept`` documents are one
tag of one issuer, keyed ``<taxonomy>__<tag>`` under the issuer's CIK (decision
A-36). ``llm`` entries are recorded provider responses keyed
``<accession>__<request-sha12>`` under the issuer's CIK (decision A-46).

A known 404 is recorded as an *absent* manifest row (decision A-52): it
carries ``absent: true``, ``key``, ``url``, ``endpoint``, ``cik``, ``fetched_at``
and ``http_status``, and no ``path``, ``sha256`` or ``bytes``, because no body
file is written. :meth:`RawCache.latest_status` reports whether the newest entry
for a key is a stored body, an absent row or never fetched; :meth:`RawCache.latest`
returns ``None`` for an absent latest row just as for a missing one, and never
returns a body older than a later absent row. An absent row followed by a real
response is superseded by the newer body. :meth:`RawCache.verify` accepts
absent rows without looking for a file.

``python -m edgarpit.rawcache verify DIR`` prints a per-issuer inventory and
``manifest OK``, or the mismatches and exit code 1.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import zstandard

MANIFEST_NAME = "manifest.jsonl"

# A ``None`` suffix means the stored file keeps the extension of the file name
# in the key (the ``documents`` endpoint: ``<accession>__<filename>``).
ENDPOINT_SUFFIX: dict[str, str | None] = {
    "submissions": ".json",
    "submissions_page": ".json",
    "companyfacts": ".json",
    "headers": ".hdr.sgml",
    "company_tickers": ".json",
    "filing_index": ".html",
    "documents": None,
    "fx": ".json",
    "frames": ".json",
    "companyconcept": ".json",
    "llm": ".json",
}

# Separates the accession from the file name in a ``documents`` key.
DOCUMENT_SEPARATOR = "__"

# Endpoints whose response is not tied to a CIK use ``_`` as the path segment
# (an empty directory name is not addressable); their manifest ``cik`` is "".
GLOBAL_CIK = "_"

_STAMP_RE = re.compile(r"\d{8}T\d{6}\d{6}Z")
_ACCESSION_RE = re.compile(r"^\d{10}-\d{2}-\d{6}$")
_ENDPOINTS = tuple(ENDPOINT_SUFFIX)


def document_key(accession: str, filename: str) -> str:
    """Return the raw-cache key of a filing document: ``<accession>__<filename>``.

    ``accession`` is ``NNNNNNNNNN-YY-NNNNNN`` and ``filename`` the EDGAR file
    name of the document (``aapl-20260730.htm``); the extension of ``filename``
    decides the stored file's extension. Raises :class:`ValueError` for a
    malformed accession, an empty file name, a file name containing a path
    separator, or a file name without an extension.
    """
    if not _ACCESSION_RE.fullmatch(accession):
        raise ValueError(f"invalid accession {accession!r}")
    if not filename or "/" in filename or "\\" in filename:
        raise ValueError(f"invalid document file name {filename!r}")
    if not Path(filename).suffix:
        raise ValueError(f"document file name has no extension: {filename!r}")
    return f"{accession}{DOCUMENT_SEPARATOR}{filename}"


def _suffix_for(endpoint: str, key: str) -> str:
    """Return the stored-file suffix for ``endpoint`` and ``key``.

    Fixed-suffix endpoints ignore the key; ``documents`` takes the extension of
    the file name after the last ``__`` in the key. Raises :class:`ValueError`
    for an unknown endpoint or a ``documents`` key without a file extension.
    """
    if endpoint not in ENDPOINT_SUFFIX:
        raise ValueError(f"unknown cache endpoint {endpoint!r}")
    suffix = ENDPOINT_SUFFIX[endpoint]
    if suffix is not None:
        return suffix
    filename = key.rpartition(DOCUMENT_SEPARATOR)[2]
    extension = Path(filename).suffix
    if not extension:
        raise ValueError(
            f"cache endpoint {endpoint!r} needs a key with a file extension, got {key!r}"
        )
    return extension


def utc_stamp(moment: datetime | None = None) -> str:
    """Return a cache file stamp: UTC ``YYYYMMDDTHHMMSSffffffZ``."""
    return (moment or datetime.now(UTC)).strftime("%Y%m%dT%H%M%S%fZ")


def _decompress(data: bytes) -> bytes:
    return zstandard.ZstdDecompressor().decompress(data)


def _read_body(path: Path) -> bytes:
    data = path.read_bytes()
    if path.name.endswith(".zst"):
        return _decompress(data)
    return data


def _candidate_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(
        path
        for path in directory.iterdir()
        if path.is_file() and path.name != MANIFEST_NAME and not path.name.endswith(".tmp")
    )


def _stamp_of(name: str, suffix: str) -> str | None:
    stem = name
    if stem.endswith(".zst"):
        stem = stem[: -len(".zst")]
    if not stem.endswith(suffix):
        return None
    stamp = stem[: -len(suffix)]
    return stamp if _STAMP_RE.fullmatch(stamp) else None


def _latest_file(directory: Path, suffix: str) -> Path | None:
    stamped = []
    for path in _candidate_files(directory):
        stamp = _stamp_of(path.name, suffix)
        if stamp is not None:
            stamped.append((stamp, path))
    if not stamped:
        return None
    return max(stamped)[1]


class CacheStatus(StrEnum):
    """Whether a cache key has a stored body, a recorded absence or no history."""

    PRESENT = "present"
    ABSENT = "absent"
    MISSING = "missing"


@dataclass
class VerifyReport:
    """Outcome of :meth:`RawCache.verify`."""

    checked: int = 0
    missing: list[str] = field(default_factory=list)
    mismatched: list[str] = field(default_factory=list)
    unlisted: list[str] = field(default_factory=list)
    inventory: dict[str, dict[str, int]] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.missing and not self.mismatched and not self.unlisted


class RawCache:
    """Immutable, manifest-hashed store for raw SEC response bodies."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self._absent_index: dict[tuple[str, str, str], tuple[str, int]] = {}
        self._path_index: dict[str, tuple[str, int]] = {}
        self._manifest_count = 0
        self._index_loaded = False

    @property
    def raw_dir(self) -> Path:
        return self.root / "raw"

    @property
    def manifest_path(self) -> Path:
        return self.raw_dir / MANIFEST_NAME

    def path_for(self, endpoint: str, cik: str, key: str, stamp: str) -> Path:
        """Return the compressed-cache path for a stamp (always ``.zst``).

        ``cik`` is the zero-padded CIK, or ``""`` for a global document such as
        ``company_tickers`` or an FX series; the empty value is stored under
        ``_`` since an empty path segment is not addressable. ``key`` is the page
        stem, the accession, a ``documents`` key (``<accession>__<filename>``,
        whose extension decides the file's extension) or the FX series id.
        """
        suffix = _suffix_for(endpoint, key)
        parts: list[str] = ["raw", endpoint, cik or GLOBAL_CIK]
        if key:
            parts.append(key)
        parts.append(f"{stamp}{suffix}.zst")
        return self.root.joinpath(*parts)

    def write(
        self,
        endpoint: str,
        cik: str,
        key: str,
        body: bytes,
        *,
        url: str,
        http_status: int,
    ) -> Path:
        """Store ``body`` under a fresh stamp; never overwrite an existing file."""
        stamp = utc_stamp()
        final = self.path_for(endpoint, cik, key, stamp)
        final.parent.mkdir(parents=True, exist_ok=True)
        compressed = zstandard.ZstdCompressor().compress(body)
        tmp = final.with_name(f"{final.name}.tmp")
        tmp.write_bytes(compressed)
        try:
            os.link(tmp, final)
        except FileExistsError:
            raise FileExistsError(f"refusing to overwrite existing cache file {final}") from None
        finally:
            tmp.unlink(missing_ok=True)
        row = {
            "path": final.relative_to(self.root).as_posix(),
            "url": url,
            "endpoint": endpoint,
            "cik": cik,
            "sha256": hashlib.sha256(body).hexdigest(),
            "bytes": len(body),
            "fetched_at": stamp,
            "http_status": http_status,
        }
        self.manifest_path.parent.mkdir(parents=True, exist_ok=True)
        with self.manifest_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        if self._index_loaded:
            relative = final.relative_to(self.root).as_posix()
            self._path_index[relative] = (stamp, self._manifest_count)
            self._manifest_count += 1
        return final

    def write_absent(
        self,
        endpoint: str,
        cik: str,
        key: str | None,
        url: str,
        http_status: int = 404,
    ) -> None:
        """Append a manifest row recording that ``url`` answered ``http_status`` (a 404).

        ``endpoint``, ``cik`` and ``key`` identify the cache entry exactly as
        for :meth:`write`; ``key`` may be ``None`` or ``""`` for the main
        document of ``submissions``, ``companyfacts`` and ``company_tickers``.
        No body file is written: the row carries ``absent: true`` and no
        ``path``, ``sha256`` or ``bytes``. It is ordered by ``fetched_at`` like
        a stored body, so a later successful :meth:`write` for the key wins and
        a later absent row makes an older body stale (see
        :meth:`latest_status`). Returns ``None``. Raises :class:`ValueError`
        for an unknown endpoint or a ``documents`` key without a file
        extension.
        """
        key_text = key or ""
        _suffix_for(endpoint, key_text)
        stamp = utc_stamp()
        row: dict[str, Any] = {
            "url": url,
            "endpoint": endpoint,
            "cik": cik,
            "key": key_text,
            "fetched_at": stamp,
            "http_status": http_status,
            "absent": True,
        }
        self.manifest_path.parent.mkdir(parents=True, exist_ok=True)
        with self.manifest_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        if self._index_loaded:
            slot = (endpoint, cik or GLOBAL_CIK, key_text)
            self._absent_index[slot] = (stamp, self._manifest_count)
            self._manifest_count += 1

    def _load_manifest_index(self) -> None:
        """Build the latest-absence and path indexes from the manifest once."""
        rows = self.manifest_rows()
        for position, row in enumerate(rows):
            stamp = row.get("fetched_at")
            if not isinstance(stamp, str):
                continue
            candidate = (stamp, position)
            if row.get("absent") is True:
                endpoint = row.get("endpoint")
                cik = row.get("cik")
                key = row.get("key")
                if isinstance(endpoint, str) and isinstance(cik, str) and isinstance(key, str):
                    slot = (endpoint, cik or GLOBAL_CIK, key)
                    current = self._absent_index.get(slot)
                    if current is None or candidate > current:
                        self._absent_index[slot] = candidate
            else:
                relative = row.get("path")
                if isinstance(relative, str):
                    current = self._path_index.get(relative)
                    if current is None or candidate > current:
                        self._path_index[relative] = candidate
        self._manifest_count = len(rows)
        self._index_loaded = True

    def _ensure_index(self) -> None:
        if not self._index_loaded:
            self._load_manifest_index()

    def _locate(self, endpoint: str, cik: str, key: str | None) -> tuple[CacheStatus, Path | None]:
        """Return the status and, when present, the newest stored body path."""
        self._ensure_index()
        suffix = _suffix_for(endpoint, key or "")
        directory = self.raw_dir / endpoint / (cik or GLOBAL_CIK)
        if key:
            directory = directory / key
        path = _latest_file(directory, suffix)
        absent = self._absent_index.get((endpoint, cik or GLOBAL_CIK, key or ""))
        if path is None:
            status = CacheStatus.ABSENT if absent is not None else CacheStatus.MISSING
            return (status, None)
        stamp = _stamp_of(path.name, suffix)
        if stamp is None:  # pragma: no cover - _latest_file only returns stamped names
            return (CacheStatus.MISSING, None)
        relative = path.relative_to(self.root).as_posix()
        present = self._path_index.get(relative)
        present_position = present[1] if present is not None else -1
        if absent is not None and (
            absent[0] > stamp or (absent[0] == stamp and absent[1] > present_position)
        ):
            return (CacheStatus.ABSENT, None)
        return (CacheStatus.PRESENT, path)

    def latest_status(self, endpoint: str, cik: str, key: str | None = None) -> CacheStatus:
        """Return whether the newest entry for a key is present, absent or missing.

        ``endpoint``, ``cik`` and ``key`` are as for :meth:`latest`. Returns
        :attr:`CacheStatus.PRESENT` when the newest entry is a stored body,
        :attr:`CacheStatus.ABSENT` when the newest manifest row for the key is
        an absent row written by :meth:`write_absent` with no newer stored body,
        and :attr:`CacheStatus.MISSING` when the cache has no entry for the key.
        Old caches without absent rows return ``PRESENT`` or ``MISSING``
        exactly as before. Raises :class:`ValueError` for an unknown endpoint
        or a ``documents`` key without a file extension.
        """
        status, _path = self._locate(endpoint, cik, key)
        return status

    def latest(self, endpoint: str, cik: str, key: str | None = None) -> bytes | None:
        """Return the body stored under the newest stamp for this key, or ``None``.

        ``key`` is the page stem or accession for the nested endpoints, the
        ``<accession>__<filename>`` key for ``documents``, the series id for
        ``fx`` and ``None`` for the main documents. ``cik`` is ``""`` for global
        documents such as ``company_tickers`` and FX series. Only files with the
        endpoint's suffix (for ``documents``: the key's extension) are
        considered, so a stale file of another type never shadows the newest
        document. Returns ``None`` when the key was never fetched and when its
        newest entry is an absent row (use :meth:`latest_status` to tell them
        apart); a body older than a later absent row is not returned.
        """
        status, path = self._locate(endpoint, cik, key)
        if status is not CacheStatus.PRESENT or path is None:
            return None
        return _read_body(path)

    def keys(self, endpoint: str, cik: str) -> list[str]:
        """Return the sorted keys stored for a CIK and endpoint.

        A key is a page stem, an accession, a ``documents`` key
        (``<accession>__<filename>``) or an FX series id, depending on the
        endpoint.
        """
        directory = self.raw_dir / endpoint / (cik or GLOBAL_CIK)
        if not directory.is_dir():
            return []
        return sorted(entry.name for entry in directory.iterdir() if entry.is_dir())

    def manifest_rows(self) -> list[dict[str, Any]]:
        if not self.manifest_path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in self.manifest_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows

    def verify(self) -> VerifyReport:
        """Check every manifest row against the stored files and vice versa."""
        report = VerifyReport()
        if not self.manifest_path.is_file():
            report.missing.append(MANIFEST_NAME)
            return report
        listed: set[str] = set()
        for row in self.manifest_rows():
            report.checked += 1
            counts = report.inventory.setdefault(row["cik"], {})
            counts[row["endpoint"]] = counts.get(row["endpoint"], 0) + 1
            if row.get("absent") is True:
                continue
            relative = row["path"]
            listed.add(relative)
            path = self.root / relative
            if not path.is_file():
                report.missing.append(relative)
                continue
            body = _read_body(path)
            if hashlib.sha256(body).hexdigest() != row["sha256"] or len(body) != row["bytes"]:
                report.mismatched.append(relative)
        for path in sorted(self.raw_dir.rglob("*")):
            if not path.is_file() or path.name == MANIFEST_NAME or path.name.endswith(".tmp"):
                continue
            relative = path.relative_to(self.root).as_posix()
            if relative not in listed:
                report.unlisted.append(relative)
        return report


def _print_report(report: VerifyReport) -> None:
    for cik in sorted(report.inventory):
        counts = report.inventory[cik]
        total = sum(counts.values())
        detail = ", ".join(
            f"{endpoint}={counts[endpoint]}" for endpoint in _ENDPOINTS if endpoint in counts
        )
        label = cik if cik else GLOBAL_CIK
        print(f"{label}: {total} files ({detail})")
    for relative in report.missing:
        print(f"missing: {relative}", file=sys.stderr)
    for relative in report.mismatched:
        print(f"sha256 mismatch: {relative}", file=sys.stderr)
    for relative in report.unlisted:
        print(f"unlisted: {relative}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m edgarpit.rawcache")
    subparsers = parser.add_subparsers(dest="command", required=True)
    verify = subparsers.add_parser("verify", help="check the manifest against the stored files")
    verify.add_argument("root", type=Path)
    args = parser.parse_args(argv)
    if args.command == "verify":
        report = RawCache(args.root).verify()
        _print_report(report)
        if report.ok:
            print("manifest OK")
            return 0
        return 1
    return 2  # pragma: no cover - argparse rejects unknown commands first


if __name__ == "__main__":
    raise SystemExit(main())
