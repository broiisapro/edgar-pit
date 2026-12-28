#!/usr/bin/env python3
"""Build the deterministic guidance reference-set sample (decision A-48, issue #146).

``tests/fixtures/guidance`` holds a fixed sample of 160 press releases for a
reference set produced by an LLM annotator (a different model from the extractor
under evaluation) and not reviewed by a person, plus the cleaned text of every
sampled document. The sample is a pure function of the live database and the
seed::

    uv run python tools/build_guidance_sample.py \
        --db build-live/edgarpit.duckdb --out tests/fixtures/guidance

Eligibility. A document is eligible when it is an ``EX-99.1`` exhibit in
``main.filings_text`` whose filing appears in ``main.events_8k`` with item
``2.02``, the filing's authoritative ``raw.filings.acceptance_ts`` is at or
after 2014-06-01T00:00:00Z, and ``raw.universe`` maps its CIK to a ticker and a
country. Each document is one candidate regardless of how many sections it has
(``EX-99.1`` exhibits are normally one ``unsegmented`` section); when a
document has several sections they are stored joined in ``section_order`` with
one blank line (``"\\n\\n"``) between consecutive sections.

Size budget. So the committed fixture stays under about 4 MB:

- Ordinary candidates must have at most 35,000 UTF-8 bytes of joined text.
- Every Canadian issuer with an eligible release is included first: one release
  per such issuer, chosen by seeded priority among its releases of at most
  45,000 UTF-8 bytes (the smallest cap under which every Canadian issuer has an
  eligible release), or its shortest release when none is under that cap.
- The remaining slots are filled from ordinary candidates only, and a document
  that would take the selected text past 4,000,000 UTF-8 bytes is skipped.

Stratification by acceptance year (UTC). Let ``N`` be ``--size`` (160) and
``R`` the Canadian reservations. First the ``N`` slots are allocated over the
acceptance years of all eligible releases in proportion to each year's eligible
count using the largest-remainder method (Hamilton; ties go to the earlier
year). If a year's quota is smaller than its reservations, the quota is raised
to the reservation count and the difference is taken one slot at a time from
the year with the most spare slots (ties to the earlier year). Each year's
remaining slots are then filled in the seeded priority order
``sha256("<seed>:<accession>:<document>")``, skipping candidates that would
put an issuer over two documents in the sample or over the byte budget.

Split by issuer. Sampled issuers are ordered by
``sha256("<seed>:split:<cik>")`` (ties by CIK); the first
``max(1, min(n - 1, (3 * n + 5) // 10))`` issuers are ``dev`` and the rest are
``test``, so an issuer is never in both splits and ``dev`` is about 30 % of
issuers.

``fiscal_year_end_month``. The modal calendar month of ``report_date`` over the
issuer's annual filings in ``raw.filings`` (forms ``10-K``, ``40-F`` and
``20-F``; amendments excluded); ties go to the month of the issuer's most recent
annual filing, then the earlier month. Guidance periods are in the issuer's
fiscal calendar, so a press release's ``FY``/``FQ`` wording needs this month
(decision A-48). ``document_date`` is the 8-K's ``report_date``, falling back to
``filing_date`` when ``report_date`` is null.

Outputs (all bytes deterministic for a fixed database, seed and size):

- ``<out>/sample.csv`` with columns ``accession, document, cik, ticker, country,
  acceptance_ts, split, fiscal_year_end_month, document_date``, ordered by
  ``acceptance_ts, accession, document``. ``acceptance_ts`` is UTC ISO-8601
  with a ``Z`` suffix; dates are ``YYYY-MM-DD``.
- ``<out>/docs/<accession>__<document>.txt``, the joined cleaned text exactly as
  stored in ``main.filings_text`` (UTF-8, no added trailing newline).

The database is opened read-only with ``TimeZone='UTC'``. Errors from missing
tables, an issuer without an annual ``report_date``, or a sample that cannot be
filled raise :class:`SampleBuildError`.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import shutil
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from fractions import Fraction
from pathlib import Path

import duckdb

DEFAULT_SEED = 20261221
DEFAULT_SIZE = 160
ELIGIBLE_FROM = datetime(2014, 6, 1, tzinfo=UTC)
MAX_PER_ISSUER = 2
ORDINARY_MAX_DOCUMENT_BYTES = 35_000
CANADIAN_MAX_DOCUMENT_BYTES = 45_000
MAX_TOTAL_DOCUMENT_BYTES = 4_000_000
ANNUAL_FORMS = ("10-K", "40-F", "20-F")
SECTION_SEPARATOR = "\n\n"
SAMPLE_COLUMNS = [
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


class SampleBuildError(RuntimeError):
    """Raised when the guidance sample cannot be built from the database."""


@dataclass(frozen=True)
class Release:
    """One eligible ``EX-99.1`` document of an Item 2.02 filing.

    ``acceptance_ts`` is the filing's UTC acceptance time, ``report_date`` and
    ``filing_date`` come from ``raw.filings``, ``section_count`` and
    ``section_bytes`` describe the ``main.filings_text`` rows of the document
    and ``document_bytes`` is the size of its joined text in UTF-8 bytes.
    """

    accession: str
    document: str
    cik: str
    ticker: str
    country: str
    filer_type: str
    acceptance_ts: datetime
    report_date: date | None
    filing_date: date
    section_count: int
    section_bytes: int

    @property
    def key(self) -> tuple[str, str]:
        """Return the ``(accession, document)`` unique key of the release."""
        return (self.accession, self.document)

    @property
    def year(self) -> int:
        """Return the UTC calendar year in which the release was accepted."""
        return self.acceptance_ts.astimezone(UTC).year

    @property
    def document_bytes(self) -> int:
        """Return the UTF-8 byte length of the document's joined text."""
        return self.section_bytes + len(SECTION_SEPARATOR.encode("utf-8")) * (
            self.section_count - 1
        )

    @property
    def document_date(self) -> date:
        """Return the 8-K ``report_date``, or ``filing_date`` when null."""
        return self.report_date if self.report_date is not None else self.filing_date


def seeded_rank(seed: int, *parts: str) -> str:
    """Return the deterministic SHA-256 rank of ``seed`` and ``parts``.

    ``parts`` are joined with ``":"`` after the seed; the digest is lowercase
    hex. The ranking never depends on Python's hash seed or dictionary order.
    """
    payload = ":".join([str(seed), *parts])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def format_acceptance(moment: datetime) -> str:
    """Return ``moment`` as a UTC ISO-8601 timestamp ending in ``Z``.

    Whole-second times use ``YYYY-MM-DDTHH:MM:SSZ``; fractional seconds are
    kept when present. A naive timestamp is rejected with ``ValueError``.
    """
    if moment.tzinfo is None:
        raise ValueError("acceptance_ts must be timezone-aware")
    utc = moment.astimezone(UTC)
    if utc.microsecond:
        return utc.isoformat().replace("+00:00", "Z")
    return utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def allocate_by_year(total: int, counts: Mapping[int, int]) -> dict[int, int]:
    """Allocate ``total`` slots over years proportionally to ``counts``.

    Uses the largest-remainder (Hamilton) method with exact rational
    arithmetic; ties go to the earlier year. ``counts`` maps each acceptance
    year to its eligible release count and must be non-empty with positive
    weights. Returns a mapping year to integer slots summing to ``total``.
    Raises ``ValueError`` for a negative total or empty/zero weights.
    """
    weight_sum = sum(counts.values())
    if total < 0:
        raise ValueError("total must be non-negative")
    if not counts or any(count < 0 for count in counts.values()) or weight_sum <= 0:
        raise ValueError("counts must be non-empty with positive total weight")
    quotas = {year: Fraction(total * count, weight_sum) for year, count in counts.items()}
    allocation = {year: int(quota) for year, quota in quotas.items()}
    remainder = total - sum(allocation.values())
    order = sorted(counts, key=lambda year: (-(quotas[year] - allocation[year]), year))
    for year in order[:remainder]:
        allocation[year] += 1
    return allocation


def adjust_for_reservations(
    targets: Mapping[int, int], reserved: Mapping[int, int]
) -> dict[int, int]:
    """Raise year quotas that are below their reserved counts.

    Any missing slot is taken one at a time from the year with the most spare
    slots (``target - reserved``, ties to the earlier year). Raises
    ``SampleBuildError`` when no year has a spare slot to give.
    """
    adjusted = dict(targets)
    for year in sorted(adjusted):
        while adjusted[year] < reserved.get(year, 0):
            donors = [
                other
                for other in sorted(adjusted)
                if other != year and adjusted[other] - reserved.get(other, 0) > 0
            ]
            if not donors:
                raise SampleBuildError(
                    f"cannot fit reservations of year {year} into the sample size"
                )
            donor = max(
                donors,
                key=lambda other: (adjusted[other] - reserved.get(other, 0), -other),
            )
            adjusted[donor] -= 1
            adjusted[year] += 1
    return adjusted


def select_releases(releases: Sequence[Release], *, seed: int, size: int) -> list[Release]:
    """Select ``size`` releases deterministically per the module docstring.

    ``releases`` are the eligible releases (duplicates or wrong documents are
    the caller's responsibility). Returns the selected releases in selection
    order. Raises ``SampleBuildError`` when ``size`` cannot be met or the size
    is smaller than the number of Canadian issuers that must be included;
    raises ``ValueError`` when inputs are empty or ``size`` is not positive.
    """
    if not releases:
        raise ValueError("no eligible releases")
    if size <= 0:
        raise ValueError("size must be positive")

    key_counts = Counter(release.key for release in releases)
    duplicates = sorted(key for key, count in key_counts.items() if count > 1)
    if duplicates:
        raise ValueError(f"duplicate eligible releases: {duplicates[0]}")

    ranked = sorted(
        releases,
        key=lambda release: (
            seeded_rank(seed, release.accession, release.document),
            release.accession,
            release.document,
        ),
    )
    by_issuer: dict[str, list[Release]] = defaultdict(list)
    for release in ranked:
        by_issuer[release.cik].append(release)

    canadian_issuers = sorted(
        cik for cik, issuer_releases in by_issuer.items() if issuer_releases[0].country == "CA"
    )
    if size < len(canadian_issuers):
        raise SampleBuildError(
            f"size {size} is smaller than the {len(canadian_issuers)} Canadian issuers "
            "that must be included"
        )
    capacity = sum(min(MAX_PER_ISSUER, len(items)) for items in by_issuer.values())
    if size > capacity:
        raise SampleBuildError(f"size {size} exceeds the {capacity}-document capacity")

    reserved: dict[str, Release] = {}
    for cik in canadian_issuers:
        issuer_releases = by_issuer[cik]
        within_cap = [
            release
            for release in issuer_releases
            if release.document_bytes <= CANADIAN_MAX_DOCUMENT_BYTES
        ]
        if within_cap:
            reserved[cik] = min(
                within_cap,
                key=lambda release: (
                    seeded_rank(seed, release.accession, release.document),
                    release.accession,
                    release.document,
                ),
            )
        else:
            reserved[cik] = min(
                issuer_releases,
                key=lambda release: (
                    release.document_bytes,
                    seeded_rank(seed, release.accession, release.document),
                    release.accession,
                    release.document,
                ),
            )

    selected = list(reserved.values())
    selected_keys = {release.key for release in selected}
    selected_issuers = Counter(release.cik for release in selected)
    reserved_by_year = Counter(release.year for release in selected)
    total_bytes = sum(release.document_bytes for release in selected)

    targets = adjust_for_reservations(
        allocate_by_year(size, Counter(release.year for release in releases)),
        reserved_by_year,
    )
    selected_by_year = Counter(reserved_by_year)

    for year in sorted(targets):
        need = targets[year] - selected_by_year.get(year, 0)
        candidates = [
            release
            for release in ranked
            if release.year == year
            and release.document_bytes <= ORDINARY_MAX_DOCUMENT_BYTES
            and release.key not in selected_keys
        ]
        for release in candidates:
            if need <= 0:
                break
            if selected_issuers[release.cik] >= MAX_PER_ISSUER:
                continue
            if total_bytes + release.document_bytes > MAX_TOTAL_DOCUMENT_BYTES:
                continue
            selected.append(release)
            selected_keys.add(release.key)
            selected_issuers[release.cik] += 1
            selected_by_year[year] += 1
            total_bytes += release.document_bytes
            need -= 1
        if need > 0:
            raise SampleBuildError(
                f"could not fill {need} slot(s) for acceptance year {year} "
                "within the issuer cap and size budget"
            )

    if len(selected) != size:
        raise SampleBuildError(f"selected {len(selected)} releases, expected {size}")
    return selected


def assign_splits(issuers: Sequence[str], *, seed: int) -> dict[str, str]:
    """Split ``issuers`` into issuer-disjoint ``dev`` and ``test`` sets.

    Issuers are ranked by ``sha256("<seed>:split:<cik>")`` (ties by CIK); the
    first ``max(1, min(n - 1, (3 * n + 5) // 10))`` are ``dev`` and the rest
    ``test``. Returns a mapping CIK to ``"dev"`` or ``"test"``. Raises
    ``ValueError`` when fewer than two issuers are given.
    """
    ordered = sorted(
        issuers,
        key=lambda cik: (seeded_rank(seed, "split", cik), cik),
    )
    unique = sorted(set(ordered))
    if len(unique) != len(ordered):
        raise ValueError("issuers must be unique")
    count = len(ordered)
    if count < 2:
        raise ValueError("at least two issuers are needed to make two splits")
    dev_count = max(1, min(count - 1, (3 * count + 5) // 10))
    return {cik: ("dev" if index < dev_count else "test") for index, cik in enumerate(ordered)}


def open_database(db_path: Path) -> duckdb.DuckDBPyConnection:
    """Open ``db_path`` read-only with ``TimeZone='UTC'`` set on the session."""
    connection = duckdb.connect(str(db_path), read_only=True)
    connection.execute("SET TimeZone='UTC'")
    return connection


def load_releases(connection: duckdb.DuckDBPyConnection) -> list[Release]:
    """Return every eligible ``EX-99.1`` release, ordered by accession/document.

    Eligibility is defined in the module docstring (Item 2.02, ``EX-99.1``,
    acceptance at or after 2014-06-01 UTC, mapped by ``raw.universe`` and
    ``raw.filings``). Raises ``SampleBuildError`` when the database is missing
    the required tables or columns.
    """
    try:
        rows = connection.execute(
            """
            SELECT
                ft.accession,
                ft.document,
                ft.cik,
                u.ticker,
                u.country,
                u.filer_type,
                f.acceptance_ts,
                f.report_date,
                f.filing_date,
                COUNT(*) AS section_count,
                SUM(OCTET_LENGTH(ENCODE(ft.text))) AS section_bytes
            FROM main.filings_text AS ft
            JOIN (
                SELECT DISTINCT accession
                FROM main.events_8k
                WHERE item_code = '2.02'
            ) AS ev ON ev.accession = ft.accession
            JOIN raw.universe AS u ON u.cik = ft.cik
            JOIN raw.filings AS f ON f.accession = ft.accession
            WHERE ft.doc_type = 'EX-99.1'
              AND f.acceptance_ts >= ?
            GROUP BY
                ft.accession,
                ft.document,
                ft.cik,
                u.ticker,
                u.country,
                u.filer_type,
                f.acceptance_ts,
                f.report_date,
                f.filing_date
            ORDER BY ft.accession, ft.document
            """,
            [ELIGIBLE_FROM],
        ).fetchall()
    except duckdb.Error as exc:
        raise SampleBuildError(f"cannot read eligible releases: {exc}") from exc

    releases: list[Release] = []
    for row in rows:
        releases.append(
            Release(
                accession=row[0],
                document=row[1],
                cik=row[2],
                ticker=row[3],
                country=row[4],
                filer_type=row[5],
                acceptance_ts=row[6],
                report_date=row[7],
                filing_date=row[8],
                section_count=int(row[9]),
                section_bytes=int(row[10]),
            )
        )
    return releases


def load_fiscal_year_end_months(
    connection: duckdb.DuckDBPyConnection, ciks: Sequence[str]
) -> dict[str, int]:
    """Return the fiscal year-end month (1-12) of each CIK in ``ciks``.

    The month is the modal calendar month of ``report_date`` across the issuer's
    annual filings in ``raw.filings`` (forms ``10-K``, ``40-F`` and ``20-F``,
    amendments excluded); ties go to the month of the issuer's most recent
    annual filing, then the earlier month. Raises ``SampleBuildError`` when an
    issuer has no annual filing with a ``report_date``.
    """
    wanted = set(ciks)
    try:
        rows = connection.execute(
            """
            SELECT
                cik,
                CAST(EXTRACT(MONTH FROM report_date) AS INTEGER) AS month,
                COUNT(*) AS filings,
                MAX(filing_date) AS latest_filing_date
            FROM raw.filings
            WHERE form IN ('10-K', '40-F', '20-F')
              AND report_date IS NOT NULL
            GROUP BY cik, month
            """
        ).fetchall()
    except duckdb.Error as exc:
        raise SampleBuildError(f"cannot read annual filings: {exc}") from exc

    grouped: dict[str, list[tuple[int, int, date]]] = defaultdict(list)
    for cik, month, filings, latest in rows:
        if cik in wanted:
            grouped[cik].append((int(filings), int(month), latest))

    months: dict[str, int] = {}
    for cik in sorted(wanted):
        candidates = grouped.get(cik)
        if not candidates:
            raise SampleBuildError(f"issuer {cik} has no annual filing with a report_date")
        _, month, _ = max(
            candidates,
            key=lambda item: (item[0], item[2].toordinal(), -item[1]),
        )
        months[cik] = month
    return months


def read_document_text(connection: duckdb.DuckDBPyConnection, accession: str, document: str) -> str:
    """Return the stored ``EX-99.1`` text of ``accession``/``document``.

    Sections are read from ``main.filings_text`` ordered by ``section_order``
    (then ``section``) and joined with one blank line (``"\\n\\n"``). Raises
    ``SampleBuildError`` when the document has no stored sections.
    """
    rows = connection.execute(
        """
        SELECT text
        FROM main.filings_text
        WHERE doc_type = 'EX-99.1'
          AND accession = ?
          AND document = ?
        ORDER BY section_order, section
        """,
        [accession, document],
    ).fetchall()
    if not rows:
        raise SampleBuildError(f"no text stored for {accession} / {document}")
    return SECTION_SEPARATOR.join(row[0] for row in rows)


def write_sample(
    connection: duckdb.DuckDBPyConnection,
    releases: Sequence[Release],
    splits: Mapping[str, str],
    fiscal_months: Mapping[str, int],
    out_dir: Path,
) -> None:
    """Write ``sample.csv`` and ``docs/<accession>__<document>.txt`` under ``out_dir``.

    The ``docs`` directory is replaced so stale documents from an earlier run
    cannot survive; other files in ``out_dir`` are left untouched. Rows are
    ordered by ``acceptance_ts, accession, document``; text files hold the
    exact joined text as UTF-8 with no added newline.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    docs_dir = out_dir / "docs"
    if docs_dir.exists():
        shutil.rmtree(docs_dir)
    docs_dir.mkdir()

    ordered = sorted(
        releases,
        key=lambda release: (
            release.acceptance_ts.astimezone(UTC),
            release.accession,
            release.document,
        ),
    )
    for release in ordered:
        text = read_document_text(connection, release.accession, release.document)
        (docs_dir / f"{release.accession}__{release.document}.txt").write_bytes(
            text.encode("utf-8")
        )

    with (out_dir / "sample.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(SAMPLE_COLUMNS)
        for release in ordered:
            writer.writerow(
                [
                    release.accession,
                    release.document,
                    release.cik,
                    release.ticker,
                    release.country,
                    format_acceptance(release.acceptance_ts),
                    splits[release.cik],
                    fiscal_months[release.cik],
                    release.document_date.isoformat(),
                ]
            )


def build_sample(
    db_path: Path,
    out_dir: Path,
    *,
    seed: int = DEFAULT_SEED,
    size: int = DEFAULT_SIZE,
) -> list[Release]:
    """Build the guidance sample from ``db_path`` into ``out_dir``.

    Opens the database read-only with ``TimeZone='UTC'``, loads eligible
    releases, selects ``size`` documents with ``seed``, computes fiscal year-end
    months, writes ``sample.csv`` and the ``docs`` tree, and returns the
    selected releases. Raises :class:`SampleBuildError` when the sample cannot
    be built.
    """
    connection = open_database(db_path)
    try:
        releases = load_releases(connection)
        selected = select_releases(releases, seed=seed, size=size)
        issuers = sorted({release.cik for release in selected})
        splits = assign_splits(issuers, seed=seed)
        fiscal_months = load_fiscal_year_end_months(connection, issuers)
        write_sample(connection, selected, splits, fiscal_months, out_dir)
    finally:
        connection.close()
    return selected


def summary_lines(releases: Sequence[Release], splits: Mapping[str, str]) -> list[str]:
    """Return human-readable count lines by split, country, year and filer type."""
    lines = [
        "by split: "
        + ", ".join(
            f"{name}={count}"
            for name, count in sorted(Counter(splits[release.cik] for release in releases).items())
        ),
        "by country: "
        + ", ".join(
            f"{name}={count}"
            for name, count in sorted(Counter(r.country for r in releases).items())
        ),
        "by year: "
        + ", ".join(
            f"{year}={count}" for year, count in sorted(Counter(r.year for r in releases).items())
        ),
        "by filer type: "
        + ", ".join(
            f"{name}={count}"
            for name, count in sorted(Counter(r.filer_type for r in releases).items())
        ),
    ]
    return lines


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser for the command line tool."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, type=Path, help="path to edgarpit.duckdb")
    parser.add_argument("--out", required=True, type=Path, help="output fixture directory")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="deterministic seed")
    parser.add_argument("--size", type=int, default=DEFAULT_SIZE, help="number of documents")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI; return 0 on success, 1 on a build error."""
    args = build_parser().parse_args(argv)
    try:
        selected = build_sample(args.db, args.out, seed=args.seed, size=args.size)
    except (SampleBuildError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    issuers = sorted({release.cik for release in selected})
    splits = assign_splits(issuers, seed=args.seed)
    print(f"wrote {len(selected)} documents to {args.out}")
    for line in summary_lines(selected, splits):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
