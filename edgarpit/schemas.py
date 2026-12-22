"""Pandera schemas for the DuckDB ``raw`` staging tables.

This module is the executable form of the staging contract (section 6 and
section 13 of ``docs/architecture.md``): the column names, order, dtypes and
nullability of the six tables the loader writes — ``raw.filings``,
``raw.events_8k``, ``raw.facts_raw``, ``raw.filings_text``, ``raw.fx_daily``
and ``raw.guidance``. ``SCHEMAS``, ``COLUMNS``, ``DUCKDB_TYPES`` and
``duckdb_ddl`` exist so that ``load.load_tables`` and the development database
builder create exactly the tables these schemas validate, and so that
``tests/fixtures/staging`` mirrors them one CSV per table.
"""

from __future__ import annotations

import re

import pandera.polars as pa
import polars as pl
from pandera.api.polars.types import PolarsData

CIK_PATTERN = r"^\d{10}$"
ACCESSION_PATTERN = r"^\d{10}-\d{2}-\d{6}$"
TAXONOMIES = ["us-gaap", "ifrs-full", "dei"]
ACCEPTANCE_TS_SOURCES = ["sgml_header", "filing_date_eod"]
SHA256_PATTERN = r"^[0-9a-f]{64}$"

# 8-K text (decision A-31): the primary document and every EX-99.1 exhibit, and
# a section named by an EDGAR item code (``2.02``) or ``unsegmented``.
DOC_TYPES = ["primary", "EX-99.1"]
UNSEGMENTED = "unsegmented"
SECTION_PATTERN = rf"^(\d{{1,2}}\.\d{{2}}|{UNSEGMENTED})$"

# FX (decision A-32): the Bank of Canada Valet daily series.
FX_SOURCES = ["valet"]

# Guidance records (decision A-45): forward-guidance items extracted from press
# releases. The schema and column lists join ``SCHEMAS``/``COLUMNS``/
# ``DUCKDB_TYPES`` and ``tests/fixtures/staging/guidance.csv`` like the other
# staging tables.
GUIDANCE_SOURCES = ["llm", "regex"]
GUIDANCE_METRICS = [
    "revenue",
    "eps_diluted",
    "eps_adjusted",
    "gross_margin",
    "operating_margin",
    "operating_income",
    "net_income",
    "ebitda_adjusted",
    "capex",
    "free_cash_flow",
    "other",
]
GUIDANCE_BASES = ["gaap", "non_gaap", "unspecified"]
GUIDANCE_PERIOD_TYPES = ["FY", "Q"]
GUIDANCE_QUALIFIERS = ["range", "point", "approximately", "at_least", "at_most"]
GUIDANCE_UNITS = ["USD", "CAD", "USD/shares", "CAD/shares", "percent"]
GUIDANCE_CURRENCIES = ["USD", "CAD"]


class FilingsSchema(pa.DataFrameModel):
    """One row per filing (section 6 ``raw.filings``)."""

    cik: str = pa.Field(str_matches=CIK_PATTERN)
    accession: str = pa.Field(str_matches=ACCESSION_PATTERN, unique=True)
    form: str
    filing_date: pl.Date
    report_date: pl.Date = pa.Field(nullable=True)
    acceptance_ts: pl.Datetime("us", "UTC")  # type: ignore[valid-type]
    acceptance_ts_source: str = pa.Field(isin=ACCEPTANCE_TS_SOURCES)
    acceptance_ts_api: pl.Datetime("us", "UTC") = pa.Field(  # type: ignore[valid-type]
        nullable=True
    )
    ts_imputed: bool
    primary_document: str = pa.Field(nullable=True)
    items: str = pa.Field(nullable=True)
    is_amendment: bool
    is_xbrl: bool
    source: str

    class Config:
        strict = True
        ordered = True


class Events8kSchema(pa.DataFrameModel):
    """One row per (8-K or 8-K/A, item) (section 6 ``raw.events_8k``)."""

    cik: str = pa.Field(str_matches=CIK_PATTERN)
    accession: str = pa.Field(str_matches=ACCESSION_PATTERN)
    form: str
    acceptance_ts: pl.Datetime("us", "UTC")  # type: ignore[valid-type]
    ts_imputed: bool
    item_code: str
    item_label: str

    class Config:
        strict = True
        ordered = True
        unique = ("accession", "item_code")


class FactsRawSchema(pa.DataFrameModel):
    """One row per companyfacts entry (section 6 ``raw.facts_raw``)."""

    cik: str = pa.Field(str_matches=CIK_PATTERN)
    taxonomy: str = pa.Field(isin=TAXONOMIES)
    concept: str
    unit: str
    value: float
    period_start: pl.Date = pa.Field(nullable=True)
    period_end: pl.Date
    fy: int = pa.Field(nullable=True)
    fp: str = pa.Field(nullable=True)
    form: str
    accession: str = pa.Field(str_matches=ACCESSION_PATTERN)
    filed: pl.Date
    frame: str = pa.Field(nullable=True)

    class Config:
        strict = True
        ordered = True


class FilingsTextSchema(pa.DataFrameModel):
    """One row per (8-K document, section) of extracted text (section 6 ``raw.filings_text``).

    ``document`` is the EDGAR file name of the source document (for example
    ``aapl-20260730.htm``), ``doc_type`` is ``primary`` for the 8-K/8-K/A
    primary document or ``EX-99.1`` for an exhibit, ``section`` is the EDGAR
    item code the text belongs to (``2.02``) or ``unsegmented`` when the
    document could not be split confidently, and ``section_order`` is the
    1-based position of the section in the document. ``text`` is the cleaned
    plain text, ``sha256`` its lowercase hex digest and ``char_count`` its
    length in characters. ``acceptance_ts`` and ``ts_imputed`` are copied from
    ``raw.filings`` for the accession, so a section is known at exactly the
    time its filing was accepted. The unique key is
    ``(accession, document, section, section_order)``.
    """

    cik: str = pa.Field(str_matches=CIK_PATTERN)
    accession: str = pa.Field(str_matches=ACCESSION_PATTERN)
    acceptance_ts: pl.Datetime("us", "UTC")  # type: ignore[valid-type]
    ts_imputed: bool
    document: str = pa.Field(str_length={"min_value": 1})
    doc_type: str = pa.Field(isin=DOC_TYPES)
    section: str = pa.Field(str_matches=SECTION_PATTERN)
    section_order: int = pa.Field(ge=1)
    text: str
    sha256: str = pa.Field(str_matches=SHA256_PATTERN)
    char_count: int = pa.Field(ge=0)

    @pa.dataframe_check
    def char_count_matches_text(  # type: ignore[misc]  # pandera passes the model class, not an instance
        cls, data: PolarsData
    ) -> pl.LazyFrame:
        """``char_count`` is the character length of ``text``."""
        matches = pl.col("char_count") == pl.col("text").str.len_chars()
        return data.lazyframe.select(matches.alias("char_count_matches_text"))

    class Config:
        strict = True
        ordered = True
        unique = ("accession", "document", "section", "section_order")


class FxDailySchema(pa.DataFrameModel):
    """One row per (series, rate date) of a daily FX series (section 6 ``raw.fx_daily``).

    ``series`` is the Bank of Canada Valet series id (``FXUSDCAD``: Canadian
    dollars per US dollar), ``rate_date`` the observation date (a business day,
    ``DATE``), ``value`` the rate in ``series``' quotation (strictly positive,
    ``DOUBLE``) and ``known_at`` the instant the rate is treated as known:
    ``rate_date`` 17:00 ``America/Toronto`` in UTC (decision A-32), which is
    never earlier than publication. ``source`` is ``valet``. The unique key is
    ``(series, rate_date)``.
    """

    series: str = pa.Field(str_length={"min_value": 1})
    rate_date: pl.Date
    value: float = pa.Field(gt=0)
    known_at: pl.Datetime("us", "UTC")  # type: ignore[valid-type]
    source: str = pa.Field(isin=FX_SOURCES)

    class Config:
        strict = True
        ordered = True
        unique = ("series", "rate_date")


class GuidanceSchema(pa.DataFrameModel):
    """One row per extracted forward-guidance item (decision A-45).

    ``source`` is the extractor (``llm`` or ``regex``), ``extractor_version``
    the prompt or pattern-set version, and ``item_no`` the 1-based position in
    the document for that source. ``metric_text`` is the document's own label,
    ``basis`` the accounting basis, ``period_type`` ``FY`` or ``Q`` with
    ``fiscal_year`` the fiscal year in the issuer's calendar and
    ``fiscal_quarter`` 1-4 only for a quarter. ``low`` and ``high`` are amounts
    in whole units or percentages in percent points (``42.5`` means 42.5 %); a
    point estimate has ``low == high`` and an open-ended range leaves the
    missing bound null. ``qualifier`` records the wording of the estimate.
    ``unit`` is one of the A-45 units and ``currency`` is null exactly when the
    unit is ``percent``. ``evidence`` is the verbatim supporting sentence
    (1-500 characters). ``acceptance_ts`` and ``ts_imputed`` are copied from
    ``raw.filings``: a guidance item is known only at its filing's acceptance
    time. The unique key is ``(accession, document, source, item_no)``.
    """

    cik: str = pa.Field(str_matches=CIK_PATTERN)
    accession: str = pa.Field(str_matches=ACCESSION_PATTERN)
    document: str = pa.Field(str_length={"min_value": 1})
    acceptance_ts: pl.Datetime("us", "UTC")  # type: ignore[valid-type]
    ts_imputed: bool
    source: str = pa.Field(isin=GUIDANCE_SOURCES)
    extractor_version: str = pa.Field(str_length={"min_value": 1})
    item_no: int = pa.Field(ge=1)
    metric: str = pa.Field(isin=GUIDANCE_METRICS)
    metric_text: str = pa.Field(str_length={"min_value": 1})
    basis: str = pa.Field(isin=GUIDANCE_BASES)
    period_type: str = pa.Field(isin=GUIDANCE_PERIOD_TYPES)
    fiscal_year: int
    fiscal_quarter: int = pa.Field(nullable=True, ge=1, le=4)
    low: float = pa.Field(nullable=True)
    high: float = pa.Field(nullable=True)
    qualifier: str = pa.Field(isin=GUIDANCE_QUALIFIERS)
    unit: str = pa.Field(isin=GUIDANCE_UNITS)
    currency: str = pa.Field(nullable=True, isin=GUIDANCE_CURRENCIES)
    evidence: str = pa.Field(str_length={"min_value": 1, "max_value": 500})

    @pa.dataframe_check
    def fiscal_quarter_matches_period_type(  # type: ignore[misc]  # pandera passes the model class, not an instance
        cls, data: PolarsData
    ) -> pl.LazyFrame:
        """``fiscal_quarter`` is null exactly when ``period_type`` is ``FY``."""
        matches = (pl.col("period_type") == "FY") == pl.col("fiscal_quarter").is_null()
        return data.lazyframe.select(matches.alias("fiscal_quarter_matches_period_type"))

    @pa.dataframe_check
    def low_le_high(  # type: ignore[misc]  # pandera passes the model class, not an instance
        cls, data: PolarsData
    ) -> pl.LazyFrame:
        """``low <= high`` whenever both bounds are present."""
        both = pl.col("low").is_not_null() & pl.col("high").is_not_null()
        ordered = ~both | (pl.col("low") <= pl.col("high"))
        return data.lazyframe.select(ordered.alias("low_le_high"))

    @pa.dataframe_check
    def currency_matches_unit(  # type: ignore[misc]  # pandera passes the model class, not an instance
        cls, data: PolarsData
    ) -> pl.LazyFrame:
        """``currency`` is null exactly when ``unit`` is ``percent``."""
        matches = (pl.col("unit") == "percent") == pl.col("currency").is_null()
        return data.lazyframe.select(matches.alias("currency_matches_unit"))

    class Config:
        strict = True
        ordered = True
        unique = ("accession", "document", "source", "item_no")


# ``raw.guidance`` column list and DuckDB types (decision A-45). They are the
# same contract entries as ``COLUMNS["guidance"]`` and
# ``DUCKDB_TYPES["guidance"]`` below.
GUIDANCE_COLUMNS: list[str] = [
    "cik",
    "accession",
    "document",
    "acceptance_ts",
    "ts_imputed",
    "source",
    "extractor_version",
    "item_no",
    "metric",
    "metric_text",
    "basis",
    "period_type",
    "fiscal_year",
    "fiscal_quarter",
    "low",
    "high",
    "qualifier",
    "unit",
    "currency",
    "evidence",
]

GUIDANCE_DUCKDB_TYPES: dict[str, str] = {
    "cik": "VARCHAR(10)",
    "accession": "VARCHAR",
    "document": "VARCHAR",
    "acceptance_ts": "TIMESTAMPTZ",
    "ts_imputed": "BOOLEAN",
    "source": "VARCHAR",
    "extractor_version": "VARCHAR",
    "item_no": "INTEGER",
    "metric": "VARCHAR",
    "metric_text": "VARCHAR",
    "basis": "VARCHAR",
    "period_type": "VARCHAR",
    "fiscal_year": "INTEGER",
    "fiscal_quarter": "INTEGER",
    "low": "DOUBLE",
    "high": "DOUBLE",
    "qualifier": "VARCHAR",
    "unit": "VARCHAR",
    "currency": "VARCHAR",
    "evidence": "VARCHAR",
}


SCHEMAS: dict[str, type[pa.DataFrameModel]] = {
    "filings": FilingsSchema,
    "events_8k": Events8kSchema,
    "facts_raw": FactsRawSchema,
    "filings_text": FilingsTextSchema,
    "fx_daily": FxDailySchema,
    "guidance": GuidanceSchema,
}

COLUMNS: dict[str, list[str]] = {
    "filings": [
        "cik",
        "accession",
        "form",
        "filing_date",
        "report_date",
        "acceptance_ts",
        "acceptance_ts_source",
        "acceptance_ts_api",
        "ts_imputed",
        "primary_document",
        "items",
        "is_amendment",
        "is_xbrl",
        "source",
    ],
    "events_8k": [
        "cik",
        "accession",
        "form",
        "acceptance_ts",
        "ts_imputed",
        "item_code",
        "item_label",
    ],
    "facts_raw": [
        "cik",
        "taxonomy",
        "concept",
        "unit",
        "value",
        "period_start",
        "period_end",
        "fy",
        "fp",
        "form",
        "accession",
        "filed",
        "frame",
    ],
    "filings_text": [
        "cik",
        "accession",
        "acceptance_ts",
        "ts_imputed",
        "document",
        "doc_type",
        "section",
        "section_order",
        "text",
        "sha256",
        "char_count",
    ],
    "fx_daily": [
        "series",
        "rate_date",
        "value",
        "known_at",
        "source",
    ],
    "guidance": GUIDANCE_COLUMNS,
}

DUCKDB_TYPES: dict[str, dict[str, str]] = {
    "filings": {
        "cik": "VARCHAR(10)",
        "accession": "VARCHAR",
        "form": "VARCHAR",
        "filing_date": "DATE",
        "report_date": "DATE",
        "acceptance_ts": "TIMESTAMPTZ",
        "acceptance_ts_source": "VARCHAR",
        "acceptance_ts_api": "TIMESTAMPTZ",
        "ts_imputed": "BOOLEAN",
        "primary_document": "VARCHAR",
        "items": "VARCHAR",
        "is_amendment": "BOOLEAN",
        "is_xbrl": "BOOLEAN",
        "source": "VARCHAR",
    },
    "events_8k": {
        "cik": "VARCHAR(10)",
        "accession": "VARCHAR",
        "form": "VARCHAR",
        "acceptance_ts": "TIMESTAMPTZ",
        "ts_imputed": "BOOLEAN",
        "item_code": "VARCHAR",
        "item_label": "VARCHAR",
    },
    "facts_raw": {
        "cik": "VARCHAR(10)",
        "taxonomy": "VARCHAR",
        "concept": "VARCHAR",
        "unit": "VARCHAR",
        "value": "DOUBLE",
        "period_start": "DATE",
        "period_end": "DATE",
        "fy": "INTEGER",
        "fp": "VARCHAR",
        "form": "VARCHAR",
        "accession": "VARCHAR",
        "filed": "DATE",
        "frame": "VARCHAR",
    },
    "filings_text": {
        "cik": "VARCHAR(10)",
        "accession": "VARCHAR",
        "acceptance_ts": "TIMESTAMPTZ",
        "ts_imputed": "BOOLEAN",
        "document": "VARCHAR",
        "doc_type": "VARCHAR",
        "section": "VARCHAR",
        "section_order": "INTEGER",
        "text": "VARCHAR",
        "sha256": "VARCHAR",
        "char_count": "INTEGER",
    },
    "fx_daily": {
        "series": "VARCHAR",
        "rate_date": "DATE",
        "value": "DOUBLE",
        "known_at": "TIMESTAMPTZ",
        "source": "VARCHAR",
    },
    "guidance": GUIDANCE_DUCKDB_TYPES,
}

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def duckdb_ddl(table: str, schema: str = "raw") -> str:
    """Return the ``CREATE TABLE`` statement for a raw table.

    ``table`` is one of the staging tables (``filings``, ``events_8k``,
    ``facts_raw``, ``filings_text``, ``fx_daily``); ``schema`` is the DuckDB
    schema to create it in. Raises ``ValueError`` for an unknown table or an
    invalid schema name.
    """
    types = DUCKDB_TYPES.get(table)
    if types is None:
        known = ", ".join(sorted(DUCKDB_TYPES))
        raise ValueError(f"unknown staging table {table!r}; expected one of {known}")
    if not _IDENTIFIER_RE.fullmatch(schema):
        raise ValueError(f"invalid DuckDB schema name {schema!r}")
    columns = ",\n    ".join(f"{name} {dtype}" for name, dtype in types.items())
    return f"CREATE TABLE {schema}.{table} (\n    {columns}\n)"
