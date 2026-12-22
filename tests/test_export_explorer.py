"""The slim explorer database written by ``export_release`` (decision A-51).

The fixture build exercises the real offline pipeline: its export must write
``explorer.duckdb`` with the materialised ``main`` tables the explorer and
query layer read and no ``raw`` tables, record its size and SHA-256 in
``manifest.json``, keep a fixed row order and produce identical bytes on a
second export. Every query function must return the same results on the slim
database as on the full one, for reported and USD reads and for 8-K events and
text. A database without the Phase 2 models still exports and works.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from edgarpit import query
from edgarpit.export import EXPLORER_DATABASE_NAME, export_release

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "sec"

pytestmark = pytest.mark.e2e

EXPLORER_TABLES = (
    "fundamentals_pit",
    "fundamentals_pit_usd",
    "ratios_pit",
    "events_8k",
    "filings",
    "filings_text",
    "universe",
    "guidance_pit",
)

FIXED_ORDER = {
    "fundamentals_pit": (
        "main.fundamentals_pit",
        "cik, field, period_start, period_end, accession",
    ),
    "fundamentals_pit_usd": (
        "main.fundamentals_pit_usd",
        "cik, field, period_start, period_end, accession",
    ),
    "ratios_pit": ("main.ratios_pit", "cik, ratio, period_start, period_end, asof_ts"),
    "events_8k": ("main.events_8k", "cik, accession, item_code"),
    "filings": ("main.filings", "cik, accession"),
    "filings_text": (
        "main.filings_text",
        "accession, document, section_order, section",
    ),
    "universe": ("raw.universe", "cik, ticker"),
    "guidance_pit": (
        "main.guidance_pit",
        "cik, accession, document, source, item_no",
    ),
}

QUERY_CASES = (
    "asof_reported",
    "asof_usd",
    "history_reported",
    "history_usd",
    "events",
    "filing_text",
    "issuers",
    "fields",
)


@dataclass(frozen=True)
class Exported:
    """The fixture build, the exported release and the parsed manifest."""

    db: Path
    out: Path
    explorer: Path
    manifest: dict[str, Any]

    @property
    def explorer_entry(self) -> dict[str, Any]:
        value = self.manifest["explorer_database"]
        assert isinstance(value, dict)
        return value


@pytest.fixture(scope="module")
def exported(tmp_path_factory: pytest.TempPathFactory) -> Exported:
    """Build the fixture database in a subprocess and export one release."""
    build_dir = tmp_path_factory.mktemp("explorer-build")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "edgarpit.cli",
            "build",
            "--offline",
            "--fixtures",
            str(FIXTURES),
            "--out",
            str(build_dir),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"build failed:\n{result.stdout}\n{result.stderr}"
    db = build_dir / "edgarpit.duckdb"
    out = tmp_path_factory.mktemp("explorer-release")
    con = duckdb.connect(str(db), read_only=True)
    try:
        export_release(con, out)
    finally:
        con.close()
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    return Exported(
        db=db,
        out=out,
        explorer=out / EXPLORER_DATABASE_NAME,
        manifest=manifest,
    )


def connect(db: Path) -> duckdb.DuckDBPyConnection:
    """Open a read-only UTC connection to ``db``."""
    con = duckdb.connect(str(db), read_only=True)
    con.execute("SET TimeZone='UTC'")
    return con


def run_query(db: Path, case: str) -> object:
    """Run one named query function against ``db``."""
    if case == "asof_reported":
        return query.asof("RY", "revenue", "2024-01-15T00:00:00Z", db=db)
    if case == "asof_usd":
        return query.asof("RY", "revenue", "2024-01-15T00:00:00Z", db=db, currency="USD")
    if case == "history_reported":
        return query.history("RY", "revenue", db=db)
    if case == "history_usd":
        return query.history("RY", "revenue", db=db, currency="USD")
    if case == "events":
        return query.events("AAPL", db=db)
    if case == "filing_text":
        return query.filing_text("AAPL", item="2.02", db=db)
    if case == "issuers":
        return query.issuers(db=db)
    if case == "fields":
        return query.fields("RY", db=db)
    raise AssertionError(f"unknown query case {case!r}")


def test_export_writes_a_materialised_explorer_database(exported: Exported) -> None:
    path = exported.explorer
    assert path.is_file()
    entry = exported.explorer_entry
    assert entry["file"] == EXPLORER_DATABASE_NAME
    assert entry["bytes"] == path.stat().st_size
    assert entry["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert entry["tables"] == list(EXPLORER_TABLES)

    # The Parquet file list and its entries are unchanged: the database is a
    # release asset recorded beside them, not a table in the Parquet list.
    assert EXPLORER_DATABASE_NAME not in [item["file"] for item in exported.manifest["files"]]

    con = connect(path)
    try:
        rows = con.execute(
            "SELECT table_schema, table_name, table_type "
            "FROM information_schema.tables "
            "WHERE table_catalog = current_database() "
            "ORDER BY table_schema, table_name"
        ).fetchall()
        assert rows == [("main", name, "BASE TABLE") for name in sorted(EXPLORER_TABLES)]
        assert con.execute(
            "SELECT count(*) FROM information_schema.schemata WHERE schema_name = 'raw'"
        ).fetchone() == (0,)
        assert con.execute(
            "SELECT count(*) FROM information_schema.views WHERE table_catalog = current_database()"
        ).fetchone() == (0,)
    finally:
        con.close()


def test_explorer_database_zstd_segment_padding_is_zeroed(exported: Exported) -> None:
    data = exported.explorer.read_bytes()
    con = connect(exported.explorer)
    try:
        block_size, total_blocks = con.execute(
            "SELECT block_size, total_blocks FROM pragma_database_size()"
        ).fetchone()
        segments = con.execute(
            "SELECT block_id, block_offset FROM pragma_storage_info('main.filings_text') "
            "WHERE compression = 'ZSTD' AND block_id >= 0"
        ).fetchall()
    finally:
        con.close()
    assert segments
    header_bytes = len(data) - int(total_blocks) * int(block_size)
    for block_id, block_offset in segments:
        segment = header_bytes + int(block_id) * int(block_size) + 8 + int(block_offset)
        assert data[segment + 12 : segment + 16] == b"\x00\x00\x00\x00"


def test_explorer_database_has_no_raw_rows_and_carries_universe(exported: Exported) -> None:
    full = connect(exported.db)
    slim = connect(exported.explorer)
    try:
        expected_universe = full.execute(
            "SELECT * FROM raw.universe ORDER BY cik, ticker"
        ).fetchall()
        assert slim.execute("SELECT * FROM main.universe ORDER BY cik, ticker").fetchall() == (
            expected_universe
        )
        assert len(expected_universe) == 3
    finally:
        full.close()
        slim.close()


@pytest.mark.parametrize("table", EXPLORER_TABLES)
def test_explorer_tables_are_ordered_by_their_fixed_key(exported: Exported, table: str) -> None:
    source, order_by = FIXED_ORDER[table]
    full = connect(exported.db)
    slim = connect(exported.explorer)
    try:
        expected = full.execute(f"SELECT * FROM {source} ORDER BY {order_by}").fetchall()
        written = slim.execute(f"SELECT * FROM main.{table}").fetchall()
        assert written == expected
    finally:
        full.close()
        slim.close()


@pytest.mark.parametrize("case", QUERY_CASES)
def test_query_functions_return_the_same_answers_on_the_explorer_database(
    exported: Exported, case: str
) -> None:
    on_full = run_query(exported.db, case)
    on_explorer = run_query(exported.explorer, case)

    assert on_full
    assert on_explorer == on_full


def explorer_rows(
    path: Path, tables: tuple[str, ...] = EXPLORER_TABLES
) -> dict[str, list[tuple[Any, ...]]]:
    """Read the named explorer tables in stored order."""
    con = connect(path)
    try:
        return {table: con.execute(f"SELECT * FROM main.{table}").fetchall() for table in tables}
    finally:
        con.close()


def test_exporting_twice_produces_the_same_explorer_database(
    exported: Exported, tmp_path: Path
) -> None:
    first_dir = tmp_path / "release-a"
    second_dir = tmp_path / "release-b"
    con = connect(exported.db)
    try:
        first = export_release(con, first_dir)
        second = export_release(con, second_dir)
    finally:
        con.close()

    first_path = first_dir / EXPLORER_DATABASE_NAME
    second_path = second_dir / EXPLORER_DATABASE_NAME
    assert first_path.read_bytes() == second_path.read_bytes()
    assert explorer_rows(first_path) == explorer_rows(second_path)
    assert first.explorer_database is not None
    assert second.explorer_database is not None
    assert first.explorer_database == second.explorer_database
    assert first.explorer_database.bytes == first_path.stat().st_size
    assert first.explorer_database.sha256 == hashlib.sha256(first_path.read_bytes()).hexdigest()

    first_json = json.loads((first_dir / "manifest.json").read_text(encoding="utf-8"))
    second_json = json.loads((second_dir / "manifest.json").read_text(encoding="utf-8"))
    assert first_json["explorer_database"] == first.explorer_database.to_json()
    assert first_json.pop("build_timestamp") != ""
    assert second_json.pop("build_timestamp") != ""
    assert first_json == second_json


_FUNDAMENTALS_DDL = """
CREATE TABLE main.fundamentals_pit (
    cik VARCHAR(10), ticker VARCHAR, field VARCHAR,
    period_start DATE, period_end DATE, period_type VARCHAR,
    accession VARCHAR, form VARCHAR, acceptance_ts TIMESTAMPTZ, ts_imputed BOOLEAN,
    value DOUBLE, unit VARCHAR, currency VARCHAR,
    source_taxonomy VARCHAR, source_concept VARCHAR, concept_rank INTEGER,
    version INTEGER, first_value DOUBLE, is_restatement BOOLEAN,
    pct_change_vs_first DOUBLE, restatement_kind VARCHAR
)
"""

_RATIOS_DDL = """
CREATE TABLE main.ratios_pit (
    cik VARCHAR, ratio VARCHAR, period_start DATE, period_end DATE, period_type VARCHAR,
    asof_ts TIMESTAMPTZ, value DOUBLE, currency VARCHAR,
    numerator_field VARCHAR, numerator_accession VARCHAR, numerator_acceptance_ts TIMESTAMPTZ,
    denominator_field VARCHAR, denominator_accession VARCHAR,
    denominator_acceptance_ts TIMESTAMPTZ
)
"""

_EVENTS_DDL = """
CREATE TABLE main.events_8k (
    cik VARCHAR, ticker VARCHAR, accession VARCHAR, form VARCHAR,
    acceptance_ts TIMESTAMPTZ, ts_imputed BOOLEAN, item_code VARCHAR, item_label VARCHAR
)
"""

_FILINGS_DDL = """
CREATE TABLE main.filings (
    cik VARCHAR(10), accession VARCHAR, form VARCHAR, filing_date DATE, report_date DATE,
    acceptance_ts TIMESTAMPTZ, acceptance_ts_source VARCHAR, acceptance_ts_api TIMESTAMPTZ,
    ts_imputed BOOLEAN, primary_document VARCHAR, items VARCHAR, is_amendment BOOLEAN,
    is_xbrl BOOLEAN, source VARCHAR, ticker VARCHAR
)
"""

_FACTS_DDL = """
CREATE TABLE raw.facts_raw (
    cik VARCHAR(10), taxonomy VARCHAR, concept VARCHAR, unit VARCHAR, value DOUBLE,
    period_start DATE, period_end DATE, fy INTEGER, fp VARCHAR, form VARCHAR,
    accession VARCHAR, filed DATE, frame VARCHAR
)
"""

_UNIVERSE_DDL = """
CREATE TABLE raw.universe (
    ticker VARCHAR, cik VARCHAR(10), name VARCHAR, country VARCHAR, filer_type VARCHAR
)
"""

_RY_CIK = "0001000275"
_RY_ACCEPTED = datetime(2023, 11, 30, 11, 45, 12, tzinfo=UTC)
_RY_RESTATED_ACCEPTED = datetime(2024, 12, 3, 21, 0, 0, tzinfo=UTC)


def write_v1_database(path: Path, *, reverse: bool = False) -> Path:
    """Write a small v1.0.0 database with no Phase 2 models."""
    con = duckdb.connect(str(path))
    try:
        con.execute("SET TimeZone='UTC'")
        con.execute("CREATE SCHEMA raw")
        for ddl in (
            _FUNDAMENTALS_DDL,
            _RATIOS_DDL,
            _EVENTS_DDL,
            _FILINGS_DDL,
            _FACTS_DDL,
            _UNIVERSE_DDL,
        ):
            con.execute(ddl)
        fundamentals = [
            (
                _RY_CIK,
                "RY",
                "revenue",
                date(2022, 11, 1),
                date(2023, 10, 31),
                "FY",
                "0001193125-23-285639",
                "40-F",
                _RY_ACCEPTED,
                False,
                56_129_000_000.0,
                "CAD",
                "CAD",
                "ifrs-full",
                "Revenue",
                1,
                1,
                56_129_000_000.0,
                False,
                None,
                "none",
            ),
            (
                _RY_CIK,
                "RY",
                "revenue",
                date(2022, 11, 1),
                date(2023, 10, 31),
                "FY",
                "0001193125-24-270294",
                "40-F",
                _RY_RESTATED_ACCEPTED,
                False,
                51_464_000_000.0,
                "CAD",
                "CAD",
                "ifrs-full",
                "Revenue",
                1,
                2,
                56_129_000_000.0,
                True,
                -0.0831,
                "revision",
            ),
        ]
        if reverse:
            fundamentals.reverse()
        con.executemany(
            f"INSERT INTO main.fundamentals_pit VALUES ({', '.join('?' for _ in fundamentals[0])})",
            fundamentals,
        )
        con.execute(
            "INSERT INTO main.ratios_pit VALUES (?, 'net_margin', ?, ?, 'FY', ?, 0.5, 'CAD', "
            "'net_income', '0001193125-23-285639', ?, 'revenue', '0001193125-23-285639', ?)",
            [
                _RY_CIK,
                date(2022, 11, 1),
                date(2023, 10, 31),
                _RY_ACCEPTED,
                _RY_ACCEPTED,
                _RY_ACCEPTED,
            ],
        )
        con.execute(
            "INSERT INTO main.events_8k VALUES "
            "(?, 'RY', '0000320193-24-000006', '8-K', ?, false, '2.02', 'Results of Operations')",
            [_RY_CIK, datetime(2024, 2, 1, 21, 30, tzinfo=UTC)],
        )
        con.execute(
            "INSERT INTO main.filings VALUES (?, '0001193125-23-285639', '40-F', ?, ?, ?, "
            "'sgml_header', ?, false, 'ry.htm', NULL, false, true, 'recent', 'RY')",
            [
                _RY_CIK,
                date(2023, 11, 30),
                date(2023, 10, 31),
                _RY_ACCEPTED,
                _RY_ACCEPTED,
            ],
        )
        con.execute(
            "INSERT INTO raw.facts_raw VALUES (?, 'ifrs-full', 'Revenue', 'CAD', 56129000000.0, "
            "?, ?, 2023, 'FY', '40-F', '0001193125-23-285639', ?, NULL)",
            [_RY_CIK, date(2022, 11, 1), date(2023, 10, 31), date(2023, 11, 30)],
        )
        con.execute(
            "INSERT INTO raw.universe VALUES ('RY', ?, 'Royal Bank', 'CA', '40-F')", [_RY_CIK]
        )
    finally:
        con.close()
    return path


def test_v1_database_exports_an_explorer_database_without_phase2_tables(tmp_path: Path) -> None:
    db = write_v1_database(tmp_path / "v1.duckdb")
    out = tmp_path / "release"
    con = duckdb.connect(str(db), read_only=True)
    try:
        manifest = export_release(con, out)
    finally:
        con.close()

    explorer = out / EXPLORER_DATABASE_NAME
    assert explorer.is_file()
    assert manifest.explorer_database is not None
    assert manifest.explorer_database.tables == (
        "fundamentals_pit",
        "ratios_pit",
        "events_8k",
        "filings",
        "universe",
    )
    assert (
        json.loads((out / "manifest.json").read_text(encoding="utf-8"))["explorer_database"]
        == manifest.explorer_database.to_json()
    )

    slim = connect(explorer)
    try:
        assert slim.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_catalog = current_database() ORDER BY table_name"
        ).fetchall() == [
            ("events_8k",),
            ("filings",),
            ("fundamentals_pit",),
            ("ratios_pit",),
            ("universe",),
        ]
    finally:
        slim.close()

    for case in ("asof_reported", "history_reported", "issuers", "fields"):
        assert run_query(explorer, case) == run_query(db, case)
    assert query.events("RY", db=explorer) == query.events("RY", db=db)


def test_v1_explorer_database_does_not_depend_on_insertion_order(tmp_path: Path) -> None:
    first_db = write_v1_database(tmp_path / "first.duckdb")
    second_db = write_v1_database(tmp_path / "second.duckdb", reverse=True)
    first_out = tmp_path / "first-release"
    second_out = tmp_path / "second-release"
    for db, out in ((first_db, first_out), (second_db, second_out)):
        con = duckdb.connect(str(db), read_only=True)
        try:
            export_release(con, out)
        finally:
            con.close()

    v1_tables = ("fundamentals_pit", "ratios_pit", "events_8k", "filings", "universe")
    first_path = first_out / EXPLORER_DATABASE_NAME
    second_path = second_out / EXPLORER_DATABASE_NAME
    assert first_path.read_bytes() == second_path.read_bytes()
    assert explorer_rows(first_path, v1_tables) == explorer_rows(second_path, v1_tables)
