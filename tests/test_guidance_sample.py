"""Checks for the committed guidance gold-set sample and its builder (issue #146).

The fixture under ``tests/fixtures/guidance`` is committed data: these tests
keep its manifest and text files consistent, check the sample invariants
(size, issuer cap, issuer-disjoint splits, acceptance cutoff, year coverage),
and check the size budget. The builder's rules (filters, Canadian guarantee,
year stratification, section joining, fiscal year-end month, split and
determinism) are exercised on small synthetic DuckDB databases.
"""

from __future__ import annotations

import csv
import importlib.util
import re
import sys
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import duckdb
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_ROOT = REPO_ROOT / "tests" / "fixtures" / "guidance"
SAMPLE_PATH = FIXTURE_ROOT / "sample.csv"
DOCS_DIR = FIXTURE_ROOT / "docs"

COLUMNS = [
    "accession",
    "document",
    "cik",
    "ticker",
    "country",
    "acceptance_ts",
    "split",
    "fiscal_year_end_month",
    "document_date",
]
ACCESSION_RE = re.compile(r"^\d{10}-\d{2}-\d{6}$")
CIK_RE = re.compile(r"^\d{10}$")
ACCEPTANCE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ELIGIBLE_FROM = datetime(2014, 6, 1, tzinfo=UTC)
SAMPLE_SIZE = 160
MAX_TOTAL_BYTES = 4_000_000
CANADIAN_ISSUERS_IN_LIVE_DB = 31


def load_builder() -> ModuleType:
    """Import ``tools/build_guidance_sample.py`` by path (it is not a package)."""
    path = REPO_ROOT / "tools" / "build_guidance_sample.py"
    spec = importlib.util.spec_from_file_location("guidance_sample_builder", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def read_sample() -> list[dict[str, str]]:
    with SAMPLE_PATH.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == COLUMNS, reader.fieldnames
        return list(reader)


# --------------------------------------------------------------------------
# The committed fixture
# --------------------------------------------------------------------------


def test_sample_has_the_contracted_columns_and_160_unique_rows() -> None:
    rows = read_sample()
    assert len(rows) == SAMPLE_SIZE
    keys = [(row["accession"], row["document"]) for row in rows]
    assert len(set(keys)) == len(keys)
    for row in rows:
        assert ACCESSION_RE.fullmatch(row["accession"]), row
        assert CIK_RE.fullmatch(row["cik"]), row
        assert row["ticker"], row
        assert row["country"] in {"CA", "US"}, row
        assert row["split"] in {"dev", "test"}, row
        assert ACCEPTANCE_RE.fullmatch(row["acceptance_ts"]), row
        assert DATE_RE.fullmatch(row["document_date"]), row
        assert 1 <= int(row["fiscal_year_end_month"]) <= 12, row
        assert "/" not in row["document"] and row["document"], row


def test_acceptance_cutoff_and_year_spread() -> None:
    rows = read_sample()
    accepted = [
        datetime.strptime(row["acceptance_ts"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        for row in rows
    ]
    assert all(moment >= ELIGIBLE_FROM for moment in accepted)
    years = Counter(moment.year for moment in accepted)
    assert set(years) == set(range(2014, 2027)), sorted(years)
    assert all(count > 0 for count in years.values())
    # The sample order in sample.csv is acceptance_ts, accession, document.
    order = [(row["acceptance_ts"], row["accession"], row["document"]) for row in rows]
    assert order == sorted(order)


def test_document_date_is_a_plausible_date() -> None:
    for row in read_sample():
        document_date = date.fromisoformat(row["document_date"])
        accepted = datetime.strptime(row["acceptance_ts"], "%Y-%m-%dT%H:%M:%SZ").date()
        # EDGAR can date a filing the day after its acceptance (report_date can
        # lead acceptance_ts by up to two days in the live build).
        assert document_date >= date(2014, 1, 1), row
        assert document_date <= accepted + timedelta(days=7), row


def test_every_sample_row_has_its_text_file_and_vice_versa() -> None:
    rows = read_sample()
    expected = {f"{row['accession']}__{row['document']}.txt" for row in rows}
    entries = list(DOCS_DIR.iterdir())
    assert all(entry.is_file() for entry in entries)
    actual = {entry.name for entry in entries}
    assert actual == expected
    for name in sorted(actual):
        body = (DOCS_DIR / name).read_bytes()
        assert body, f"{name} is empty"
        body.decode("utf-8")


def test_at_most_two_documents_per_issuer() -> None:
    rows = read_sample()
    per_issuer = Counter(row["cik"] for row in rows)
    assert max(per_issuer.values()) <= 2
    by_issuer_attributes: dict[str, set[tuple[str, str, str, str]]] = defaultdict(set)
    for row in rows:
        by_issuer_attributes[row["cik"]].add(
            (
                row["ticker"],
                row["country"],
                row["fiscal_year_end_month"],
                row["split"],
            )
        )
    assert all(len(attributes) == 1 for attributes in by_issuer_attributes.values())


def test_splits_are_issuer_disjoint_and_about_30_70() -> None:
    rows = read_sample()
    splits_by_issuer: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        splits_by_issuer[row["cik"]].add(row["split"])
    assert all(len(splits) == 1 for splits in splits_by_issuer.values())

    issuer_split = {cik: next(iter(splits)) for cik, splits in splits_by_issuer.items()}
    dev_issuers = sum(1 for split in issuer_split.values() if split == "dev")
    assert 0.25 <= dev_issuers / len(issuer_split) <= 0.35

    document_split = Counter(row["split"] for row in rows)
    assert document_split["dev"] + document_split["test"] == SAMPLE_SIZE
    assert 0.25 <= document_split["dev"] / SAMPLE_SIZE <= 0.35


def test_all_canadian_issuers_with_eligible_releases_are_included() -> None:
    rows = read_sample()
    canadian = {row["cik"] for row in rows if row["country"] == "CA"}
    # The live build has 31 Canadian issuers with an eligible Item 2.02 release;
    # the synthetic builder test checks the inclusion rule itself.
    assert len(canadian) == CANADIAN_ISSUERS_IN_LIVE_DB


def test_total_fixture_size_stays_under_four_megabytes() -> None:
    rows = read_sample()
    doc_files = [DOCS_DIR / f"{row['accession']}__{row['document']}.txt" for row in rows]
    total = SAMPLE_PATH.stat().st_size + sum(path.stat().st_size for path in doc_files)
    assert total < MAX_TOTAL_BYTES, total
    builder = load_builder()
    assert max(path.stat().st_size for path in doc_files) <= builder.CANADIAN_MAX_DOCUMENT_BYTES


# --------------------------------------------------------------------------
# Synthetic database helpers
# --------------------------------------------------------------------------


def add_filing(
    con: duckdb.DuckDBPyConnection,
    *,
    cik: str,
    accession: str,
    form: str = "8-K",
    filing_date: date,
    report_date: date | None,
    acceptance_ts: datetime,
    item_code: str | None = "2.02",
) -> None:
    con.execute(
        """
        INSERT INTO raw.filings
            (cik, accession, form, filing_date, report_date, acceptance_ts)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [cik, accession, form, filing_date, report_date, acceptance_ts],
    )
    if item_code is not None:
        con.execute(
            """
            INSERT INTO main.events_8k (cik, accession, form, acceptance_ts, item_code)
            VALUES (?, ?, ?, ?, ?)
            """,
            [cik, accession, form, acceptance_ts, item_code],
        )


def add_text(
    con: duckdb.DuckDBPyConnection,
    *,
    cik: str,
    accession: str,
    document: str,
    acceptance_ts: datetime,
    sections: list[tuple[str, int, str]],
    doc_type: str = "EX-99.1",
) -> None:
    for section, section_order, text in sections:
        con.execute(
            """
            INSERT INTO main.filings_text
                (cik, accession, acceptance_ts, doc_type, document,
                 section, section_order, text)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                cik,
                accession,
                acceptance_ts,
                doc_type,
                document,
                section,
                section_order,
                text,
            ],
        )


def build_synthetic_database(path: Path) -> None:
    """Create a tiny database with every filter and edge case of the sampler."""
    con = duckdb.connect(str(path))
    con.execute("CREATE SCHEMA raw")
    con.execute(
        """
        CREATE TABLE raw.universe
            (ticker VARCHAR, cik VARCHAR, name VARCHAR, country VARCHAR, filer_type VARCHAR)
        """
    )
    con.execute(
        """
        CREATE TABLE raw.filings
            (cik VARCHAR, accession VARCHAR, form VARCHAR, filing_date DATE,
             report_date DATE, acceptance_ts TIMESTAMPTZ)
        """
    )
    con.execute(
        """
        CREATE TABLE main.events_8k
            (cik VARCHAR, accession VARCHAR, form VARCHAR, acceptance_ts TIMESTAMPTZ,
             item_code VARCHAR)
        """
    )
    con.execute(
        """
        CREATE TABLE main.filings_text
            (cik VARCHAR, accession VARCHAR, acceptance_ts TIMESTAMPTZ,
             doc_type VARCHAR, document VARCHAR, section VARCHAR,
             section_order INTEGER, text VARCHAR)
        """
    )
    universe = [
        ("CAA", "0000000001", "Canadian A", "CA", "10-K"),
        ("CAB", "0000000002", "Canadian B", "CA", "40-F"),
        ("USC", "0000000003", "US C", "US", "10-K"),
        ("USD", "0000000004", "US D", "US", "10-K"),
        ("USE", "0000000005", "US E", "US", "10-K"),
        ("USF", "0000000006", "US F", "US", "10-K"),
    ]
    con.executemany("INSERT INTO raw.universe VALUES (?, ?, ?, ?, ?)", universe)

    # Annual filings for the fiscal-year-end month rule. CAA has many 10-K/A
    # amendments in month 6 that must not outvote its December 10-Ks.
    annual = [
        ("0000000001", "0000000001-20-000001", "10-K", date(2020, 2, 14), date(2019, 12, 31)),
        ("0000000001", "0000000001-21-000001", "10-K", date(2021, 2, 12), date(2020, 12, 31)),
        ("0000000001", "0000000001-20-900001", "10-K/A", date(2020, 8, 1), date(2020, 6, 30)),
        ("0000000001", "0000000001-20-900002", "10-K/A", date(2020, 8, 2), date(2020, 6, 30)),
        ("0000000001", "0000000001-20-900003", "10-K/A", date(2020, 8, 3), date(2020, 6, 30)),
        ("0000000002", "0000000002-21-000001", "40-F", date(2021, 3, 15), date(2020, 6, 30)),
        ("0000000002", "0000000002-22-000001", "40-F", date(2022, 3, 15), date(2021, 6, 30)),
        ("0000000002", "0000000002-22-900001", "40-F/A", date(2022, 4, 1), date(2021, 11, 30)),
        ("0000000003", "0000000003-15-000001", "10-K", date(2015, 3, 1), date(2015, 1, 31)),
        ("0000000003", "0000000003-16-000001", "10-K", date(2016, 3, 1), date(2016, 1, 31)),
        ("0000000004", "0000000004-15-000001", "10-K", date(2015, 11, 1), date(2015, 8, 31)),
        ("0000000004", "0000000004-16-000001", "10-K", date(2016, 11, 1), date(2016, 8, 31)),
        ("0000000005", "0000000005-15-000001", "10-K", date(2015, 12, 1), date(2015, 9, 30)),
        ("0000000006", "0000000006-16-000001", "10-K", date(2016, 12, 1), date(2016, 9, 30)),
    ]
    for cik, accession, form, filing_date, report_date in annual:
        con.execute(
            """
            INSERT INTO raw.filings
                (cik, accession, form, filing_date, report_date, acceptance_ts)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                cik,
                accession,
                form,
                filing_date,
                report_date,
                datetime(filing_date.year, filing_date.month, filing_date.day, 12, tzinfo=UTC),
            ],
        )

    # CAA: one eligible release whose document has two sections.
    caa_accepted = datetime(2015, 3, 10, 12, tzinfo=UTC)
    add_filing(
        con,
        cik="0000000001",
        accession="0000000001-15-000001",
        filing_date=date(2015, 3, 10),
        report_date=date(2015, 3, 9),
        acceptance_ts=caa_accepted,
    )
    add_text(
        con,
        cik="0000000001",
        accession="0000000001-15-000001",
        document="caa-ex991.htm",
        acceptance_ts=caa_accepted,
        sections=[("unsegmented", 1, "Alpha first."), ("unsegmented", 2, "Alpha second.")],
    )

    # CAB: one eligible release, longer than the Canadian cap (fallback path) and
    # with a null report_date so document_date falls back to filing_date.
    cab_accepted = datetime(2016, 5, 4, 15, tzinfo=UTC)
    add_filing(
        con,
        cik="0000000002",
        accession="0000000002-16-000001",
        filing_date=date(2016, 5, 4),
        report_date=None,
        acceptance_ts=cab_accepted,
    )
    add_text(
        con,
        cik="0000000002",
        accession="0000000002-16-000001",
        document="cab-ex991.htm",
        acceptance_ts=cab_accepted,
        sections=[("unsegmented", 1, "Long Canadian " * 4000)],
    )

    # USC and USD: three eligible releases each across 2015-2017, one per year.
    for cik, ticker, acceptance in [
        ("0000000003", "usc", datetime(2015, 6, 1, 10, tzinfo=UTC)),
        ("0000000004", "usd", datetime(2015, 9, 1, 10, tzinfo=UTC)),
    ]:
        for year in (2015, 2016, 2017):
            accession = f"{cik}-{str(year)[2:]}-000100"
            accepted = acceptance.replace(year=year)
            report_date = accepted.date().replace(day=1)
            add_filing(
                con,
                cik=cik,
                accession=accession,
                filing_date=report_date,
                report_date=report_date,
                acceptance_ts=accepted,
            )
            add_text(
                con,
                cik=cik,
                accession=accession,
                document=f"{ticker}-{year}.htm",
                acceptance_ts=accepted,
                sections=[("unsegmented", 1, f"{ticker.upper()} release {year}.")],
            )

    # USC also has a primary document that must not be selected.
    add_text(
        con,
        cik="0000000003",
        accession="0000000003-15-000100",
        document="usc-primary.htm",
        acceptance_ts=datetime(2015, 6, 1, 10, tzinfo=UTC),
        sections=[("2.02", 1, "Primary document.")],
        doc_type="primary",
    )

    # USE: acceptable form but accepted one second before the cutoff.
    use_accepted = datetime(2014, 5, 31, 23, 59, 59, tzinfo=UTC)
    add_filing(
        con,
        cik="0000000005",
        accession="0000000005-14-000001",
        filing_date=date(2014, 5, 31),
        report_date=date(2014, 5, 31),
        acceptance_ts=use_accepted,
    )
    add_text(
        con,
        cik="0000000005",
        accession="0000000005-14-000001",
        document="use-ex991.htm",
        acceptance_ts=use_accepted,
        sections=[("unsegmented", 1, "Too old.")],
    )

    # USF: 8-K with only item 9.01, so its EX-99.1 is not an Item 2.02 release.
    usf_accepted = datetime(2016, 1, 1, 12, tzinfo=UTC)
    add_filing(
        con,
        cik="0000000006",
        accession="0000000006-16-000001",
        filing_date=date(2016, 1, 1),
        report_date=date(2016, 1, 1),
        acceptance_ts=usf_accepted,
        item_code="9.01",
    )
    add_text(
        con,
        cik="0000000006",
        accession="0000000006-16-000001",
        document="usf-ex991.htm",
        acceptance_ts=usf_accepted,
        sections=[("unsegmented", 1, "Not an earnings release.")],
    )

    # CIK outside raw.universe: excluded by the universe join.
    unknown_accepted = datetime(2016, 2, 2, 12, tzinfo=UTC)
    add_filing(
        con,
        cik="0000000007",
        accession="0000000007-16-000001",
        filing_date=date(2016, 2, 2),
        report_date=date(2016, 2, 2),
        acceptance_ts=unknown_accepted,
    )
    add_text(
        con,
        cik="0000000007",
        accession="0000000007-16-000001",
        document="unknown-ex991.htm",
        acceptance_ts=unknown_accepted,
        sections=[("unsegmented", 1, "Unknown issuer.")],
    )
    con.close()


def read_csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


# --------------------------------------------------------------------------
# Builder rules on the synthetic database
# --------------------------------------------------------------------------


def test_builder_is_deterministic_and_applies_all_rules(tmp_path: Path) -> None:
    builder = load_builder()
    db_path = tmp_path / "synthetic.duckdb"
    build_synthetic_database(db_path)
    out_one = tmp_path / "one"
    out_two = tmp_path / "two"

    selected_one = builder.build_sample(db_path, out_one, seed=7, size=5)
    selected_two = builder.build_sample(db_path, out_two, seed=7, size=5)

    connection = builder.open_database(db_path)
    try:
        eligible = builder.load_releases(connection)
    finally:
        connection.close()
    eligible_ciks = {release.cik for release in eligible}
    assert "0000000005" not in eligible_ciks  # accepted before the cutoff
    assert "0000000006" not in eligible_ciks  # no Item 2.02 on the filing
    assert "0000000007" not in eligible_ciks  # issuer absent from raw.universe
    assert all(release.document != "usc-primary.htm" for release in eligible)
    assert all(release.acceptance_ts >= ELIGIBLE_FROM for release in eligible)

    assert len(selected_one) == 5
    assert [r.key for r in selected_one] == [r.key for r in selected_two]

    def tree(root: Path) -> dict[str, bytes]:
        return {
            path.relative_to(root).as_posix(): path.read_bytes()
            for path in sorted(root.rglob("*"))
            if path.is_file()
        }

    tree_one = tree(out_one)
    assert tree_one == tree(out_two)

    # Re-running into an existing output replaces the docs directory.
    (out_one / "docs" / "stale.txt").write_text("stale", encoding="utf-8")
    builder.build_sample(db_path, out_one, seed=7, size=5)
    assert tree(out_one) == tree_one

    rows = read_csv_rows(out_one / "sample.csv")
    assert list(rows[0]) == COLUMNS
    assert len(rows) == 5
    by_cik: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        by_cik[row["cik"]].append(row)

    # Filters: no pre-cutoff document, no non-2.02 document, no primary row, no
    # unmapped issuer; Canadian issuers are both present (CAB via the fallback).
    assert "0000000005" not in by_cik
    assert "0000000006" not in by_cik
    assert "0000000007" not in by_cik
    assert set(by_cik) <= {
        "0000000001",
        "0000000002",
        "0000000003",
        "0000000004",
    }
    assert "0000000001" in by_cik and "0000000002" in by_cik
    assert all(row["document"] != "usc-primary.htm" for row in rows)
    assert max(len(items) for items in by_cik.values()) <= 2

    # Fiscal year-end months: 10-K/A amendments do not outvote CAA's 10-Ks.
    months = {row["cik"]: row["fiscal_year_end_month"] for row in rows}
    assert months["0000000001"] == "12"
    assert months["0000000002"] == "6"
    assert months["0000000003"] == "1"
    assert months["0000000004"] == "8"

    # CAB's long release is included by the Canadian fallback and its null
    # report_date falls back to filing_date.
    cab = by_cik["0000000002"][0]
    assert cab["document_date"] == "2016-05-04"
    assert (out_one / "docs" / f"{cab['accession']}__{cab['document']}.txt").read_bytes() == (
        "Long Canadian " * 4000
    ).encode("utf-8")

    # CAA's two stored sections are joined in section_order with one blank line.
    caa = by_cik["0000000001"][0]
    assert (out_one / "docs" / f"{caa['accession']}__{caa['document']}.txt").read_text(
        encoding="utf-8"
    ) == "Alpha first.\n\nAlpha second."

    # Split is issuer-disjoint and every sampled issuer has one split.
    splits_by_issuer: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        splits_by_issuer[row["cik"]].add(row["split"])
    assert all(len(splits) == 1 for splits in splits_by_issuer.values())
    assert {row["split"] for row in rows} <= {"dev", "test"}

    # Rows are ordered by acceptance timestamp and the header is stable.
    moments = [row["acceptance_ts"] for row in rows]
    assert moments == sorted(moments)


def test_inclusion_cap_and_error_limits(tmp_path: Path) -> None:
    builder = load_builder()

    def release(cik: str, accession: str, document: str, year: int, country: str = "US") -> Any:
        return builder.Release(
            accession=accession,
            document=document,
            cik=cik,
            ticker=cik[-1],
            country=country,
            filer_type="10-K",
            acceptance_ts=datetime(year, 6, 1, 12, tzinfo=UTC),
            report_date=date(year, 5, 31),
            filing_date=date(year, 6, 1),
            section_count=1,
            section_bytes=10,
        )

    releases = [
        release("0000000001", "0000000001-20-000001", "x1.htm", 2020),
        release("0000000001", "0000000001-20-000002", "x2.htm", 2020),
        release("0000000001", "0000000001-20-000003", "x3.htm", 2020),
        release("0000000002", "0000000002-20-000001", "y1.htm", 2020),
        release("0000000002", "0000000002-20-000002", "y2.htm", 2020),
        release("0000000009", "0000000009-20-000001", "z1.htm", 2020, "CA"),
    ]
    for seed in range(20):
        selected = builder.select_releases(releases, seed=seed, size=4)
        counts = Counter(item.cik for item in selected)
        assert len(selected) == 4
        assert max(counts.values()) <= 2
        assert counts["0000000009"] == 1, "the Canadian issuer must always be included"

    with pytest.raises(builder.SampleBuildError):
        builder.select_releases(releases, seed=11, size=6)  # capacity is 5
    with pytest.raises(ValueError):
        builder.select_releases(releases, seed=11, size=0)

    # Ordinary candidates above 35 KB are not drawn, and a document that would
    # push the selected text past 4 MB is skipped (here a huge Canadian fallback).
    oversized = builder.Release(
        accession="0000000009-20-000001",
        document="huge.htm",
        cik="0000000009",
        ticker="9",
        country="CA",
        filer_type="10-K",
        acceptance_ts=datetime(2020, 6, 1, 12, tzinfo=UTC),
        report_date=date(2020, 5, 31),
        filing_date=date(2020, 6, 1),
        section_count=1,
        section_bytes=3_999_995,
    )
    with pytest.raises(builder.SampleBuildError):
        builder.select_releases(
            [oversized, release("0000000002", "0000000002-20-000001", "small.htm", 2020)],
            seed=1,
            size=2,
        )
    huge_ordinary = builder.Release(
        accession="0000000001-20-000001",
        document="huge.htm",
        cik="0000000001",
        ticker="1",
        country="US",
        filer_type="10-K",
        acceptance_ts=datetime(2020, 6, 1, 12, tzinfo=UTC),
        report_date=date(2020, 5, 31),
        filing_date=date(2020, 6, 1),
        section_count=1,
        section_bytes=3_999_995,
    )
    for seed in range(20):
        chosen = builder.select_releases(
            [
                release("0000000009", "0000000009-20-000001", "z1.htm", 2020, "CA"),
                huge_ordinary,
                release("0000000002", "0000000002-20-000001", "small.htm", 2020),
            ],
            seed=seed,
            size=2,
        )
        assert len(chosen) == 2
        assert all(item.document != "huge.htm" for item in chosen)

    canadian_pair = [
        release("0000000008", "0000000008-20-000001", "p1.htm", 2020, "CA"),
        release("0000000009", "0000000009-20-000001", "z1.htm", 2020, "CA"),
    ]
    with pytest.raises(builder.SampleBuildError):
        builder.select_releases(canadian_pair, seed=11, size=1)


def test_year_allocation_and_split_helpers() -> None:
    builder = load_builder()
    assert builder.allocate_by_year(5, {2015: 3, 2016: 3, 2017: 2}) == {
        2015: 2,
        2016: 2,
        2017: 1,
    }
    # Equal remainders give the earlier year the extra slot.
    assert builder.allocate_by_year(2, {2020: 1, 2021: 1, 2022: 1}) == {
        2020: 1,
        2021: 1,
        2022: 0,
    }
    assert builder.adjust_for_reservations({2020: 1, 2021: 1}, {2020: 2}) == {
        2020: 2,
        2021: 0,
    }
    with pytest.raises(builder.SampleBuildError):
        builder.adjust_for_reservations({2020: 1}, {2020: 2})

    splits = builder.assign_splits(["0000000001", "0000000002", "0000000003", "0000000004"], seed=1)
    assert list(splits.values()).count("dev") == 1
    assert set(splits.values()) == {"dev", "test"}
    assert (
        list(builder.assign_splits(["0000000001", "0000000002"], seed=1).values()).count("dev") == 1
    )
    with pytest.raises(ValueError):
        builder.assign_splits(["0000000001"], seed=1)
    with pytest.raises(ValueError):
        builder.assign_splits(["0000000001", "0000000001"], seed=1)


def test_fiscal_year_end_month_rule_and_tie_breaks() -> None:
    builder = load_builder()
    con = duckdb.connect(":memory:")
    con.execute("CREATE SCHEMA raw")
    con.execute(
        """
        CREATE TABLE raw.filings
            (cik VARCHAR, form VARCHAR, filing_date DATE, report_date DATE)
        """
    )
    rows = [
        # mode wins over a newer single filing
        ("mode", "10-K", date(2021, 2, 1), date(2020, 12, 31)),
        ("mode", "10-K", date(2022, 2, 1), date(2021, 12, 31)),
        ("mode", "10-K", date(2023, 4, 1), date(2023, 3, 31)),
        # amendments are ignored
        ("amend", "10-K", date(2021, 2, 1), date(2020, 6, 30)),
        ("amend", "10-K/A", date(2022, 2, 1), date(2021, 9, 30)),
        ("amend", "10-K/A", date(2023, 2, 1), date(2022, 9, 30)),
        # equal counts: the most recent annual filing's month wins
        ("tie", "10-K", date(2021, 5, 1), date(2020, 3, 31)),
        ("tie", "10-K", date(2022, 5, 1), date(2021, 9, 30)),
    ]
    con.executemany(
        "INSERT INTO raw.filings VALUES (?, ?, ?, ?)",
        rows,
    )
    months = builder.load_fiscal_year_end_months(con, ["mode", "amend", "tie"])
    assert months == {"amend": 6, "mode": 12, "tie": 9}
    with pytest.raises(builder.SampleBuildError):
        builder.load_fiscal_year_end_months(con, ["missing"])
    con.close()


def test_cli_accepts_the_documented_flags(tmp_path: Path) -> None:
    builder = load_builder()
    db_path = tmp_path / "synthetic.duckdb"
    build_synthetic_database(db_path)
    out_dir = tmp_path / "cli-out"
    exit_code = builder.main(
        ["--db", str(db_path), "--out", str(out_dir), "--seed", "7", "--size", "5"]
    )
    assert exit_code == 0
    assert len(read_csv_rows(out_dir / "sample.csv")) == 5
    assert (out_dir / "docs").is_dir()
