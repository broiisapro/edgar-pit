"""Deterministic Parquet release with a manifest (FR-1.11, decision S-7, A-51).

:func:`export_release` writes one Parquet file per released table
(``fundamentals_pit``, ``ratios_pit``, ``events_8k``, ``filings``,
``facts_raw``) plus ``manifest.json``. The Phase 2 tables ship in the same
release when the database holds them (decisions A-32 and A-38):
``fundamentals_pit_usd`` and ``filings_text`` from schema ``main`` and
``fx_daily`` from schema ``raw``. The Phase 3 table ships when the database
holds it (decision A-50): ``guidance`` from ``main.guidance_pit``. A v1.0.0
database has none of them and exports exactly the five Phase 1 files.

It also writes the slim ``explorer.duckdb`` for the hosted explorer (decision
A-51): the ``main`` tables and views the explorer and query layer read
(``fundamentals_pit``, ``fundamentals_pit_usd``, ``ratios_pit``, ``events_8k``,
``filings``, ``filings_text``, the ``universe`` table they draw issuer metadata
from and ``guidance_pit`` when the database carries it), materialised as
ordinary tables in schema ``main`` and with no ``raw`` tables. The
materialised tables are optional one by one, so a database without the Phase 2
or Phase 3 models still yields an explorer database it can read. Its name, size
in bytes, SHA-256 and table list are recorded under
``explorer_database`` in ``manifest.json``.

- every file is written with ``COPY ... ORDER BY`` over the table's key
  columns and fixed writer settings (ZSTD, fixed row-group size), and the data
  files carry no build timestamps or random ids, so exporting the same database
  twice produces byte-identical files;
- the build timestamp, the database file name and the SEC fetch date range
  (min/max ``fetched_at``) live in ``manifest.json`` only; the range comes from
  a raw ``manifest.jsonl`` when one is given, else from the ``build-info.json``
  the builder writes next to the database, else it is ``None``;
- each manifest file entry carries the file size in bytes, the row count, the
  SHA-256 of the written file and the schema (column names and types); the
  ``filings_text`` entry also carries ``text_bytes``, the uncompressed UTF-8
  size of the section text, so a release reviewer sees the size budget of the
  one table whose rows can be arbitrarily long;
- ``explorer.duckdb`` is built from a fresh file with every materialised table
  created in a fixed order and selected with a fixed ``ORDER BY``, using one
  thread, DuckDB storage compatibility version ``v1.2.0`` and without ALP or
  Roaring compression, so its content is deterministic; its size and SHA-256
  are recorded in the manifest.

The connection is used read-only in practice (the CLI opens it that way);
writing the Parquet files and attaching the temporary explorer database do not
modify the source database.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

PARQUET_ROW_GROUP_SIZE = 100_000
# ``filings_text`` rows are prose or a flattened table, commonly tens of
# kilobytes where a fundamentals row is tens of bytes. A reader touches only
# the row groups it needs (each section is a self-contained cell), so a smaller
# group keeps a scan of a few filings cheap and bounds the dictionary page of a
# group; 10_000 sections stay within a few megabytes uncompressed, a size that
# still compresses well under ZSTD. The default 100_000 would put hundreds of
# megabytes of text in one group.
FILINGS_TEXT_ROW_GROUP_SIZE = 10_000
PARQUET_COMPRESSION = "ZSTD"

EXPLORER_DATABASE_NAME = "explorer.duckdb"

_BLOCK_HEADER_BYTES = 8
_ZSTD_SEGMENT_PADDING_OFFSET = 12
_CHECKSUM_MULTIPLIER = 0xBF58476D1CE4E5B9
_CHECKSUM_REMAINDER = 0xC6A4A7935BD1E995
_UINT64_MASK = (1 << 64) - 1


@dataclass(frozen=True)
class ExportTable:
    """One released table: its name, SQL source and deterministic row order.

    ``order_by`` is the table's key (section 6/7 of ``docs/architecture.md``),
    so two exports of the same rows write the same bytes whatever order the
    rows were inserted in. ``row_group_size`` is the Parquet row-group size for
    this table (rows, not bytes). ``text_column`` names the free-text column
    whose uncompressed UTF-8 size the manifest reports, when the table has one.
    """

    name: str
    source: str
    order_by: str
    row_group_size: int = PARQUET_ROW_GROUP_SIZE
    text_column: str | None = None


EXPORTS: tuple[ExportTable, ...] = (
    ExportTable(
        name="fundamentals_pit",
        source="main.fundamentals_pit",
        order_by="cik, field, period_start, period_end, accession",
    ),
    ExportTable(
        name="ratios_pit",
        source="main.ratios_pit",
        order_by="cik, ratio, period_start, period_end, asof_ts",
    ),
    ExportTable(
        name="events_8k",
        source="main.events_8k",
        order_by="cik, accession, item_code",
    ),
    ExportTable(name="filings", source="main.filings", order_by="cik, accession"),
    ExportTable(
        name="facts_raw",
        source="raw.facts_raw",
        order_by="cik, taxonomy, concept, unit, period_start, period_end, accession",
    ),
)

# The Phase 2 tables (decisions A-32 and A-38). They are written only when the
# database has them, so a v1.0.0 database keeps its exact Phase 1 release.
PHASE2_EXPORTS: tuple[ExportTable, ...] = (
    ExportTable(
        name="fundamentals_pit_usd",
        source="main.fundamentals_pit_usd",
        order_by="cik, field, period_start, period_end, accession",
    ),
    ExportTable(
        name="filings_text",
        source="main.filings_text",
        order_by="accession, document, section_order, section",
        row_group_size=FILINGS_TEXT_ROW_GROUP_SIZE,
        text_column="text",
    ),
    ExportTable(name="fx_daily", source="raw.fx_daily", order_by="series, rate_date"),
)

# The Phase 3 guidance table (decision A-50). It is written only when the
# database has the model, so a database without guidance storage keeps its
# exact earlier release.
PHASE3_EXPORTS: tuple[ExportTable, ...] = (
    ExportTable(
        name="guidance",
        source="main.guidance_pit",
        order_by="cik, accession, document, source, item_no",
    ),
)


@dataclass(frozen=True)
class ExplorerTable:
    """One materialised table of ``explorer.duckdb`` (decision A-51).

    ``name`` is the table name inside the explorer database's ``main`` schema,
    ``sources`` are the full-database tables to try in order (the first one
    that exists is copied; ``universe`` accepts a main copy or the raw
    reference table the dbt views join), and ``order_by`` fixes the row order
    written to the file. ``optional`` tables are omitted when none of their
    sources exists, which keeps a database without the Phase 2 models
    exportable.
    """

    name: str
    sources: tuple[str, ...]
    order_by: str
    optional: bool = False


# The explorer and query layer read only these main models; the full database
# is materialised from views over raw on export because the explorer database
# carries no raw tables (decision A-51). ``universe`` is the issuer table the
# dbt views join to attach tickers and is copied into ``main`` so all issuer
# metadata travels with the slim database.
EXPLORER_TABLES: tuple[ExplorerTable, ...] = (
    ExplorerTable(
        name="fundamentals_pit",
        sources=("main.fundamentals_pit",),
        order_by="cik, field, period_start, period_end, accession",
    ),
    ExplorerTable(
        name="fundamentals_pit_usd",
        sources=("main.fundamentals_pit_usd",),
        order_by="cik, field, period_start, period_end, accession",
        optional=True,
    ),
    ExplorerTable(
        name="ratios_pit",
        sources=("main.ratios_pit",),
        order_by="cik, ratio, period_start, period_end, asof_ts",
    ),
    ExplorerTable(
        name="events_8k",
        sources=("main.events_8k",),
        order_by="cik, accession, item_code",
    ),
    ExplorerTable(
        name="filings",
        sources=("main.filings",),
        order_by="cik, accession",
    ),
    ExplorerTable(
        name="filings_text",
        sources=("main.filings_text",),
        order_by="accession, document, section_order, section",
        optional=True,
    ),
    ExplorerTable(
        name="universe",
        sources=("main.universe", "raw.universe"),
        order_by="cik, ticker",
        optional=True,
    ),
    ExplorerTable(
        name="guidance_pit",
        sources=("main.guidance_pit",),
        order_by="cik, accession, document, source, item_no",
        optional=True,
    ),
)


@dataclass(frozen=True)
class FileEntry:
    """Manifest entry for one written Parquet file."""

    table: str
    file: str
    rows: int
    sha256: str
    bytes: int
    schema: dict[str, str]
    text_bytes: int | None = None

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "table": self.table,
            "file": self.file,
            "rows": self.rows,
            "sha256": self.sha256,
            "bytes": self.bytes,
            "schema": self.schema,
        }
        if self.text_bytes is not None:
            payload["text_bytes"] = self.text_bytes
        return payload


@dataclass(frozen=True)
class ExplorerDatabaseEntry:
    """Manifest entry for the slim ``explorer.duckdb`` database.

    ``bytes`` is the file size on disk and ``sha256`` its lowercase hex
    digest; ``tables`` lists the materialised ``main`` tables in creation
    order.
    """

    file: str
    bytes: int
    sha256: str
    tables: tuple[str, ...]

    def to_json(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "bytes": self.bytes,
            "sha256": self.sha256,
            "tables": list(self.tables),
        }


@dataclass(frozen=True)
class FetchRange:
    """The oldest and newest ``fetched_at`` stamps in a raw manifest."""

    min: str
    max: str

    def to_json(self) -> dict[str, Any]:
        return {"min": self.min, "max": self.max}


@dataclass(frozen=True)
class Manifest:
    """The release manifest: everything that varies between two exports."""

    build_timestamp: str
    database: str | None
    sec_fetch_range: FetchRange | None
    files: list[FileEntry]
    explorer_database: ExplorerDatabaseEntry | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "build_timestamp": self.build_timestamp,
            "database": self.database,
            "sec_fetch_range": (
                None if self.sec_fetch_range is None else self.sec_fetch_range.to_json()
            ),
            "files": [entry.to_json() for entry in self.files],
            "explorer_database": (
                None if self.explorer_database is None else self.explorer_database.to_json()
            ),
        }


def _scalar(con: duckdb.DuckDBPyConnection, sql: str) -> Any:
    row = con.execute(sql).fetchone()
    if row is None:  # pragma: no cover - aggregate queries always return a row
        raise RuntimeError(f"query returned no row: {sql}")
    return row[0]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _schema(con: duckdb.DuckDBPyConnection, source: str) -> dict[str, str]:
    rows = con.execute(f"DESCRIBE SELECT * FROM {source}").fetchall()
    return {str(row[0]): str(row[1]) for row in rows}


def _table_exists(con: duckdb.DuckDBPyConnection, source: str) -> bool:
    """Return whether ``source`` (``schema.table``) exists as a table or view.

    DuckDB lists both kinds in ``information_schema.tables``; a dbt model may be
    materialised either way, and the export reads whichever is present.
    """
    schema, _, table = source.partition(".")
    row = con.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_schema = ? AND table_name = ? LIMIT 1",
        [schema, table],
    ).fetchone()
    return row is not None


def _text_bytes(con: duckdb.DuckDBPyConnection, table: ExportTable) -> int | None:
    """Return the uncompressed UTF-8 size of ``table``'s text column, or ``None``.

    ``strlen`` counts bytes (``length`` counts characters); ``sum`` over no rows
    is 0, so an empty table reports 0 rather than nothing.
    """
    if table.text_column is None:
        return None
    return int(
        _scalar(con, f"SELECT coalesce(sum(strlen({table.text_column})), 0) FROM {table.source}")
    )


def _database_name(con: duckdb.DuckDBPyConnection) -> str | None:
    for _id, _name, file in con.execute("PRAGMA database_list").fetchall():
        if file:
            return Path(file).name
    return None


def _fetch_range(raw_manifest: Path | None) -> FetchRange | None:
    """Read min/max ``fetched_at`` from a raw cache manifest, when given."""
    if raw_manifest is None:
        return None
    path = Path(raw_manifest)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise FileNotFoundError(f"cannot read raw manifest {path}: {exc}") from exc
    stamps: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            stamp = row["fetched_at"]
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise ValueError(f"malformed raw manifest {path} line {number}: {exc}") from exc
        if not isinstance(stamp, str) or not stamp:
            raise ValueError(f"malformed raw manifest {path} line {number}: no fetched_at")
        stamps.append(stamp)
    if not stamps:
        return None
    return FetchRange(min=min(stamps), max=max(stamps))


def _build_info_fetch_range(build_info: Path) -> FetchRange | None:
    """Read ``sec_fetch_range`` from a ``build-info.json`` written by the builder.

    Returns ``None`` when the document carries no range (a cache with an empty
    manifest). Raises :class:`FileNotFoundError` when the file cannot be read
    and :class:`ValueError` when it is not an object with a string ``min`` and
    ``max`` under ``sec_fetch_range``.
    """
    path = Path(build_info)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise FileNotFoundError(f"cannot read build info {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"malformed build info {path}: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError(f"malformed build info {path}: expected a JSON object")
    value = document.get("sec_fetch_range")
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"malformed build info {path}: sec_fetch_range is not an object")
    minimum, maximum = value.get("min"), value.get("max")
    if not isinstance(minimum, str) or not isinstance(maximum, str):
        raise ValueError(f"malformed build info {path}: sec_fetch_range needs min and max")
    return FetchRange(min=minimum, max=maximum)


def _checksum_remainder(data: bytes) -> int:
    """Return DuckDB's checksum of a tail shorter than eight bytes."""
    value = ((len(data) * _CHECKSUM_REMAINDER) & _UINT64_MASK) ^ 0xE17A1465
    for number, byte in enumerate(data):
        value ^= byte << (8 * number)
    value = (value * _CHECKSUM_REMAINDER) & _UINT64_MASK
    value ^= value >> 47
    value = (value * _CHECKSUM_REMAINDER) & _UINT64_MASK
    return value ^ (value >> 47)


def _block_checksum(data: bytes) -> int:
    """Return DuckDB's 64-bit checksum for a database block payload."""
    if len(data) < 8:
        return _checksum_remainder(data)
    full = len(data) - len(data) % 8
    value = 0x1505
    for (word,) in struct.iter_unpack("<Q", data[:full]):
        value ^= (word * _CHECKSUM_MULTIPLIER) & _UINT64_MASK
    if full != len(data):
        value ^= _checksum_remainder(data[full:])
    return value & _UINT64_MASK


def _normalise_zstd_segment_padding(path: Path, tables: list[str]) -> None:
    """Zero DuckDB's uninitialised ZSTD segment padding and refresh checksums.

    DuckDB's ``ZSTD`` column segment header carries four unused bytes that
    the writer does not initialise; on some platforms they differ between
    otherwise identical exports and change the block checksum. Every
    ``ZSTD`` segment reported by ``pragma_storage_info`` is found through its
    block and offset, those four bytes are zeroed, and the affected block
    checksums are recomputed with DuckDB's own checksum function.
    """
    reader = duckdb.connect(str(path), read_only=True)
    try:
        size_row = reader.execute(
            "SELECT block_size, total_blocks FROM pragma_database_size()"
        ).fetchone()
        segments: list[tuple[int, int]] = []
        for name in tables:
            segments.extend(
                (int(block_id), int(block_offset))
                for block_id, block_offset in reader.execute(
                    "SELECT block_id, block_offset FROM "
                    f"pragma_storage_info('main.{name}') "
                    "WHERE compression = 'ZSTD' AND block_id >= 0"
                ).fetchall()
            )
    finally:
        reader.close()
    if not segments:
        return
    if size_row is None:  # pragma: no cover - pragma_database_size always returns one row
        raise RuntimeError(f"{path.name}: pragma_database_size returned no row")
    block_size = int(size_row[0])
    header_bytes = len(path.read_bytes()) - int(size_row[1]) * block_size
    data = bytearray(path.read_bytes())
    touched: set[int] = set()
    for block_id, block_offset in segments:
        start = header_bytes + block_id * block_size
        segment = start + _BLOCK_HEADER_BYTES + block_offset
        padding = segment + _ZSTD_SEGMENT_PADDING_OFFSET
        if start < 0 or start + block_size > len(data) or padding + 4 > start + block_size:
            raise RuntimeError(f"{path.name}: ZSTD segment in block {block_id} is out of range")
        data[padding : padding + 4] = b"\x00\x00\x00\x00"
        touched.add(block_id)
    for block_id in touched:
        start = header_bytes + block_id * block_size
        checksum = _block_checksum(bytes(data[start + _BLOCK_HEADER_BYTES : start + block_size]))
        struct.pack_into("<Q", data, start, checksum)
    path.write_bytes(data)


def _explorer_table_sources(con: duckdb.DuckDBPyConnection) -> list[tuple[ExplorerTable, str]]:
    """Return the ``(table, source)`` pairs to materialise in ``explorer.duckdb``.

    A required table keeps its first source so a missing one raises DuckDB's
    catalog error; an optional table uses the first source that exists and is
    skipped when none does.
    """
    selected: list[tuple[ExplorerTable, str]] = []
    for table in EXPLORER_TABLES:
        if not table.optional:
            selected.append((table, table.sources[0]))
            continue
        source = next((name for name in table.sources if _table_exists(con, name)), None)
        if source is not None:
            selected.append((table, source))
    return selected


def _materialise_explorer_database(
    con: duckdb.DuckDBPyConnection, out: Path
) -> ExplorerDatabaseEntry:
    """Write ``<out>/explorer.duckdb`` and return its manifest entry.

    ``con`` is a connection to the source database (usually read-only). The
    selected tables from :data:`EXPLORER_TABLES` are created in a fresh file
    as materialised tables in schema ``main``, each with its fixed ``ORDER BY``
    and in the fixed list order, then the temporary directory's file is moved
    over ``<out>/explorer.duckdb``. The database file contains no raw tables
    and no views.

    One thread and compatibility version ``v1.2.0`` are used while
    materialising: that version enables ZSTD string compression, so the long
    8-K text stays small, while later compatibility versions write a
    non-reproducible file header. ALP and Roaring compression are disabled
    because they also leave non-reproducible bytes in their output. The
    unused padding field in DuckDB's ZSTD segment headers is zeroed and the
    affected checksums recomputed, so two exports of the fixture build are
    byte-identical across platforms and allocators too.
    """
    selected = _explorer_table_sources(con)
    target = out / EXPLORER_DATABASE_NAME
    alias = "explorer_export"
    previous_threads = int(_scalar(con, "SELECT current_setting('threads')"))
    previous_disabled = str(_scalar(con, "SELECT current_setting('disabled_compression_methods')"))
    previous_version = str(_scalar(con, "SELECT current_setting('storage_compatibility_version')"))
    disabled = [method.strip() for method in previous_disabled.split(",") if method.strip()]
    for method in ("alp", "roaring"):
        if method not in {existing.lower() for existing in disabled}:
            disabled.append(method)
    con.execute("SET threads = 1")
    con.execute("SET storage_compatibility_version = 'v1.2.0'")
    con.execute(f"SET disabled_compression_methods = '{', '.join(disabled)}'")
    try:
        with tempfile.TemporaryDirectory(prefix=".explorer-", dir=out) as temporary:
            staged = Path(temporary) / EXPLORER_DATABASE_NAME
            literal = staged.as_posix().replace("'", "''")
            con.execute(f"ATTACH '{literal}' AS {alias} (READ_WRITE)")
            try:
                for table, source in selected:
                    con.execute(
                        f"CREATE TABLE {alias}.main.{table.name} AS "
                        f"SELECT * FROM {source} ORDER BY {table.order_by}"
                    )
            finally:
                con.execute(f"DETACH DATABASE {alias}")
            _normalise_zstd_segment_padding(staged, [table.name for table, _source in selected])
            os.replace(staged, target)
    finally:
        con.execute(f"SET disabled_compression_methods = '{previous_disabled}'")
        con.execute(f"SET storage_compatibility_version = '{previous_version}'")
        con.execute(f"SET threads = {previous_threads}")
    return ExplorerDatabaseEntry(
        file=target.name,
        bytes=target.stat().st_size,
        sha256=_sha256(target),
        tables=tuple(table.name for table, _source in selected),
    )


def export_release(
    con: duckdb.DuckDBPyConnection,
    out_dir: Path | str,
    *,
    raw_manifest: Path | None = None,
    build_info: Path | None = None,
) -> Manifest:
    """Write the Parquet release, ``explorer.duckdb`` and ``manifest.json`` under ``out_dir``.

    Every table in :data:`EXPORTS` becomes ``<out_dir>/<table>.parquet`` with a
    deterministic row order and fixed writer settings; re-exporting the same
    database overwrites the files byte-for-byte identically. Each table in
    :data:`PHASE2_EXPORTS` is added when a table or view of that name exists in
    the database (``main.fundamentals_pit_usd``, ``main.filings_text``,
    ``raw.fx_daily``) and :data:`PHASE3_EXPORTS` when ``main.guidance_pit``
    exists (``guidance.parquet``), so a v1.0.0 database exports the same five
    files as before, a Phase 2 database ships eight and a Phase 3 database
    ships nine. A table that is absent is
    skipped and no file of its name is written; files from an earlier export
    into the same directory are left in place, so export into a fresh
    directory and treat ``manifest.json`` as the list of what the release
    contains.

    :data:`EXPLORER_TABLES` are materialised into ``<out_dir>/explorer.duckdb``
    (decision A-51): the slim database the hosted explorer downloads, holding
    only schema ``main`` tables, each sorted by its fixed key, and no raw
    tables. Tables whose source is absent (the Phase 2 models on a v1.0.0
    database) are omitted; a required Phase 1 model that is absent raises
    :class:`duckdb.Error`. The file is replaced atomically and its tables hold
    the same rows in the same fixed row order on every export; the file's size
    and SHA-256 are recorded in the manifest.

    ``manifest.json`` carries the build timestamp, the database file name, the
    SEC fetch date range, a per-file size in bytes, row count, SHA-256 and
    schema, and an ``explorer_database`` object with the explorer database's
    file name, size in bytes, SHA-256 and materialised tables; ``filings_text``
    also reports ``text_bytes``, the uncompressed UTF-8 size of ``text``. The
    fetch range comes from ``raw_manifest`` (a raw cache ``manifest.jsonl``)
    when given, else from ``build_info`` (the ``build-info.json`` of a built
    database), else it is ``None``; a raw manifest with no rows and a build
    info without a range also yield ``None``. Timestamps in the manifest are
    UTC ISO-8601 with a ``Z`` suffix. Raises :class:`duckdb.Error` for a
    missing Phase 1 table or a failed write,
    :class:`FileNotFoundError`/:class:`ValueError` for a bad raw manifest or
    build info.
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    con.execute("SET TimeZone='UTC'")
    if raw_manifest is not None:
        fetch_range = _fetch_range(raw_manifest)
    elif build_info is not None:
        fetch_range = _build_info_fetch_range(build_info)
    else:
        fetch_range = None
    tables = list(EXPORTS)
    tables.extend(table for table in PHASE2_EXPORTS if _table_exists(con, table.source))
    tables.extend(table for table in PHASE3_EXPORTS if _table_exists(con, table.source))
    entries: list[FileEntry] = []
    for table in tables:
        target = out / f"{table.name}.parquet"
        literal = target.as_posix().replace("'", "''")
        con.execute(
            f"COPY (SELECT * FROM {table.source} ORDER BY {table.order_by}) "
            f"TO '{literal}' (FORMAT PARQUET, COMPRESSION {PARQUET_COMPRESSION}, "
            f"ROW_GROUP_SIZE {table.row_group_size}, OVERWRITE)"
        )
        entries.append(
            FileEntry(
                table=table.name,
                file=target.name,
                rows=int(_scalar(con, f"SELECT count(*) FROM {table.source}")),
                sha256=_sha256(target),
                bytes=target.stat().st_size,
                schema=_schema(con, table.source),
                text_bytes=_text_bytes(con, table),
            )
        )
    explorer_database = _materialise_explorer_database(con, out)
    manifest = Manifest(
        build_timestamp=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        database=_database_name(con),
        sec_fetch_range=fetch_range,
        files=entries,
        explorer_database=explorer_database,
    )
    (out / "manifest.json").write_text(
        json.dumps(manifest.to_json(), ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    return manifest
