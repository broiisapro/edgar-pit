"""The explorer's Phase 3 guidance panel (decision A-50)."""

from __future__ import annotations

import html
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import doubles
import duckdb
import pandas as pd
import pit_tables
import pytest
from streamlit.testing.v1 import AppTest

from edgarpit import query
from explorer import app as explorer

APP_PATH = Path(__file__).resolve().parents[1] / "explorer" / "app.py"
AAPL_CIK = "0000320193"
RY_CIK = "0001000275"
T1 = datetime(2025, 10, 30, 20, 5, tzinfo=UTC)
T2 = datetime(2026, 1, 29, 21, 30, 0, tzinfo=UTC)
A1 = "0000320193-25-000080"
A2 = "0000320193-26-000010"
RY_ACCESSION = "0001000275-25-000010"
REVENUE_EVIDENCE = (
    "The Company expects first quarter revenue between $105 billion and $110 billion."
)
RAISED_EVIDENCE = (
    "The Company now expects first quarter revenue between $110 billion and $115 billion."
)
MARGIN_EVIDENCE = "We anticipate gross margin of approximately 46.5% for the first quarter."
EPS_EVIDENCE = "We expect fiscal 2026 adjusted earnings per share of C$14.25."
DOLLARS_EVIDENCE = (
    "The Company expects fiscal 2027 revenue between $51.5 billion and $53.5 billion."
)
SPECIAL_CHARS_EVIDENCE = (
    "Guidance: *before* _taxes_ `net` [link](https://example.com/a) <b>bold</b> "
    "~~old~~ :smile: :red[red] :blue-background[bg] :material/home: :streamlit: "
    "-- -> >= <= ~= & line one\n- leading bullet\n# leading heading"
)

ROWS = [
    doubles.GuidanceRow(
        cik=AAPL_CIK,
        accession=A1,
        document="a8kexhibit991.htm",
        acceptance_ts=T1,
        metric="revenue",
        metric_text="total revenue",
        basis="gaap",
        period_type="Q",
        fiscal_year=2026,
        fiscal_quarter=1,
        low=105_000_000_000.0,
        high=110_000_000_000.0,
        qualifier="range",
        unit="USD",
        currency="USD",
        evidence=REVENUE_EVIDENCE,
    ),
    doubles.GuidanceRow(
        cik=AAPL_CIK,
        accession=A1,
        document="a8kexhibit991.htm",
        acceptance_ts=T1,
        item_no=2,
        metric="gross_margin",
        metric_text="gross margin",
        basis="gaap",
        period_type="Q",
        fiscal_year=2026,
        fiscal_quarter=1,
        low=46.5,
        high=46.5,
        qualifier="approximately",
        unit="percent",
        currency=None,
        evidence=MARGIN_EVIDENCE,
    ),
    doubles.GuidanceRow(
        cik=AAPL_CIK,
        accession=A2,
        document="a8kexhibit991q1.htm",
        acceptance_ts=T2,
        metric="revenue",
        metric_text="total revenue",
        basis="gaap",
        period_type="Q",
        fiscal_year=2026,
        fiscal_quarter=1,
        low=110_000_000_000.0,
        high=115_000_000_000.0,
        qualifier="range",
        unit="USD",
        currency="USD",
        evidence=RAISED_EVIDENCE,
    ),
    doubles.GuidanceRow(
        cik=RY_CIK,
        accession=RY_ACCESSION,
        document="ry-ex991.htm",
        acceptance_ts=T1,
        source="regex",
        metric="eps_adjusted",
        metric_text="adjusted earnings per share",
        basis="non_gaap",
        period_type="FY",
        fiscal_year=2026,
        low=14.25,
        high=14.25,
        qualifier="point",
        unit="CAD/shares",
        currency="CAD",
        evidence=EPS_EVIDENCE,
    ),
]

FUNDAMENTALS = [
    pit_tables.FundamentalRow(
        cik=AAPL_CIK,
        ticker="AAPL",
        field="revenue",
        value=102_500_000_000.0,
        period_end=date(2025, 9, 27),
        accession="0000320193-25-000070",
        acceptance_ts=T1,
    ),
    pit_tables.FundamentalRow(
        cik=RY_CIK,
        ticker="RY",
        field="revenue",
        value=51_464_000_000.0,
        period_end=date(2023, 10, 31),
        accession="0001193125-24-270294",
        acceptance_ts=T1,
        form="40-F",
        unit="CAD",
        currency="CAD",
    ),
]

EVENTS = [
    pit_tables.EventRow(
        cik=AAPL_CIK,
        ticker="AAPL",
        accession=A1,
        acceptance_ts=T1,
        item_code="2.02",
    )
]


def build_db(path: Path, rows: list[doubles.GuidanceRow] | None = None) -> Path:
    con = pit_tables.build_pit_db(FUNDAMENTALS, EVENTS, path=path)
    try:
        doubles.create_guidance_tables(con, doubles.guidance_frame(ROWS if rows is None else rows))
    finally:
        con.close()
    return path


SPECIAL_ROWS = [
    doubles.GuidanceRow(
        cik=AAPL_CIK,
        accession=A1,
        document="a8kexhibit991.htm",
        acceptance_ts=T1,
        metric="revenue",
        metric_text="total revenue",
        basis="gaap",
        period_type="Q",
        fiscal_year=2026,
        fiscal_quarter=1,
        low=51_500_000_000.0,
        high=53_500_000_000.0,
        qualifier="range",
        unit="USD",
        currency="USD",
        evidence=DOLLARS_EVIDENCE,
    ),
    doubles.GuidanceRow(
        cik=AAPL_CIK,
        accession=A1,
        document="a8kexhibit991.htm",
        acceptance_ts=T1,
        item_no=2,
        metric="gross_margin",
        metric_text="gross margin",
        basis="gaap",
        period_type="Q",
        fiscal_year=2026,
        fiscal_quarter=1,
        low=46.5,
        high=46.5,
        qualifier="approximately",
        unit="percent",
        currency=None,
        evidence=SPECIAL_CHARS_EVIDENCE,
    ),
]


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return build_db(tmp_path / "edgarpit.duckdb")


@pytest.fixture
def v1_db_path(tmp_path: Path) -> Path:
    path = tmp_path / "v1.duckdb"
    pit_tables.build_pit_db(FUNDAMENTALS, EVENTS, path=path).close()
    return path


@pytest.fixture
def app_test(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[AppTest]:
    monkeypatch.setenv("EDGARPIT_DB", str(db_path))
    at = AppTest.from_file(str(APP_PATH), default_timeout=30)
    at.run()
    yield at


def guidance_table(at: AppTest) -> pd.DataFrame:
    return next(
        element.value
        for element in at.dataframe
        if "evidence" in element.value.columns and "filing" in element.value.columns
    )


def has_guidance_table(at: AppTest) -> bool:
    return any(
        "evidence" in element.value.columns and "filing" in element.value.columns
        for element in at.dataframe
    )


def select_issuer(at: AppTest, prefix: str) -> None:
    issuer_box = at.sidebar.selectbox(key="issuer")
    issuer_box.set_value(next(option for option in issuer_box.options if option.startswith(prefix)))
    at.run()


def test_table_exists_reads_the_guidance_model(db_path: Path, v1_db_path: Path) -> None:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        assert explorer.table_exists(con, "main.guidance_pit") is True
    finally:
        con.close()
    assert explorer.table_exists(db_path, "main.guidance_pit") is True
    assert explorer.table_exists(v1_db_path, "main.guidance_pit") is False


def test_guidance_frame_has_evidence_and_filing_link(db_path: Path) -> None:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        rows = query.guidance("AAPL", T2, db=con)
    finally:
        con.close()

    frame = explorer.guidance_frame(rows)

    assert frame.columns == [
        "metric",
        "metric_text",
        "basis",
        "period_type",
        "fiscal_year",
        "fiscal_quarter",
        "low",
        "high",
        "unit",
        "qualifier",
        "source",
        "evidence",
        "accepted",
        "accession",
        "filing",
    ]
    assert frame["metric"].to_list() == ["gross_margin", "revenue"]
    assert frame["evidence"].to_list() == [MARGIN_EVIDENCE, RAISED_EVIDENCE]
    assert frame["accepted"].to_list() == [
        "2025-10-30T20:05:00Z",
        "2026-01-29T21:30:00Z",
    ]
    assert frame["filing"].to_list()[1] == (
        "https://www.sec.gov/Archives/edgar/data/320193/"
        "000032019326000010/0000320193-26-000010-index.htm"
    )


def test_guidance_panel_shows_latest_known_items_evidence_and_link(
    app_test: AppTest,
) -> None:
    assert not app_test.exception
    assert "Guidance" in [subheader.value for subheader in app_test.subheader]
    frame = guidance_table(app_test)
    revenue = frame[frame["metric"] == "revenue"].iloc[0].to_dict()
    assert revenue["low"] == 110_000_000_000.0
    assert revenue["high"] == 115_000_000_000.0
    assert revenue["evidence"] == RAISED_EVIDENCE
    assert revenue["source"] == "llm"
    assert revenue["filing"] == (
        "https://www.sec.gov/Archives/edgar/data/320193/"
        "000032019326000010/0000320193-26-000010-index.htm"
    )
    markdown = " ".join(element.value for element in app_test.markdown)
    assert RAISED_EVIDENCE in markdown
    assert "0000320193-26-000010-index.htm" in markdown

    # Moving the as-of back before the raised filing shows the earlier guidance.
    app_test.date_input(key="asof").set_value(date(2025, 11, 1))
    app_test.run()
    earlier_frame = guidance_table(app_test)
    earlier = earlier_frame[earlier_frame["metric"] == "revenue"].iloc[0].to_dict()
    assert earlier["low"] == 105_000_000_000.0
    assert earlier["high"] == 110_000_000_000.0
    assert earlier["evidence"] == REVENUE_EVIDENCE

    # Before any guidance was accepted the panel is empty.
    app_test.date_input(key="asof").set_value(date(2025, 1, 1))
    app_test.run()
    assert not app_test.exception
    assert not has_guidance_table(app_test)
    assert any("no guidance known" in message.value for message in app_test.info)


def test_guidance_source_switch_reads_regex_rows(app_test: AppTest) -> None:
    select_issuer(app_test, "RY")
    assert not app_test.exception
    # The default all-sources view includes RY's regex row.
    frame = guidance_table(app_test)
    assert frame["metric"].tolist() == ["eps_adjusted"]
    assert frame["unit"].tolist() == ["CAD/shares"]
    assert frame["source"].tolist() == ["regex"]
    assert frame["evidence"].tolist() == [EPS_EVIDENCE]
    assert frame["filing"].tolist() == [
        "https://www.sec.gov/Archives/edgar/data/1000275/"
        "000100027525000010/0001000275-25-000010-index.htm"
    ]

    source_radio = app_test.sidebar.radio(key="guidance_source")
    assert source_radio.options == ["all", "llm", "regex"]
    source_radio.set_value("llm")
    app_test.run()
    assert not app_test.exception
    assert not has_guidance_table(app_test)
    assert any("no llm guidance known" in message.value for message in app_test.info)

    app_test.sidebar.radio(key="guidance_source").set_value("regex")
    app_test.run()
    assert guidance_table(app_test)["source"].tolist() == ["regex"]


def test_a_database_without_guidance_hides_the_panel(
    v1_db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EDGARPIT_DB", str(v1_db_path))
    at = AppTest.from_file(str(APP_PATH), default_timeout=30)
    at.run()

    assert not at.exception
    assert "Guidance" not in [subheader.value for subheader in at.subheader]
    assert all(radio.label != "Guidance source" for radio in at.sidebar.radio)
    assert not has_guidance_table(at)


def _evidence_span(line: str) -> str:
    start_marker = '<span style="white-space: pre-wrap">'
    end_marker = "</span></div>"
    assert line.startswith("<div>")
    assert line.endswith(end_marker)
    start = line.index(start_marker) + len(start_marker)
    return line[start : -len(end_marker)]


def test_html_text_escapes_markup_breaks_and_material_slash() -> None:
    text = 'a $1 *b* <c> & d\n# e :material/home: "q"'
    assert explorer._html_text(text) == (
        'a $1 *b* &lt;c&gt; &amp; d&#10;# e &#58;material/home: "q"'
    )


def test_guidance_evidence_is_shown_as_literal_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = build_db(tmp_path / "special.duckdb", SPECIAL_ROWS)
    monkeypatch.setenv("EDGARPIT_DB", str(db_path))
    at = AppTest.from_file(str(APP_PATH), default_timeout=30)
    at.run()

    assert not at.exception
    lines = [element.value for element in at.markdown]
    dollars_line = next(line for line in lines if "<strong>revenue · Q 2026 Q1</strong>" in line)
    special_line = next(
        line for line in lines if "<strong>gross_margin · Q 2026 Q1</strong>" in line
    )

    assert dollars_line.startswith("<div>")
    assert '<a href="https://www.sec.gov/Archives/edgar/data/320193/' in dollars_line
    assert ">filing index</a>" in dollars_line
    assert "\n" not in dollars_line
    assert _evidence_span(dollars_line) == DOLLARS_EVIDENCE

    assert special_line.startswith("<div>")
    assert "<b>bold</b>" not in special_line
    assert "&lt;b&gt;bold&lt;/b&gt;" in special_line
    assert "\n" not in special_line
    assert "&#10;- leading bullet&#10;# leading heading" in special_line
    assert ":material/" not in special_line
    assert "&#58;material/home:" in special_line
    assert html.unescape(_evidence_span(special_line)) == SPECIAL_CHARS_EVIDENCE


def test_guidance_line_keeps_bold_metric_period_and_filing_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = build_db(tmp_path / "keyline.duckdb", SPECIAL_ROWS)
    monkeypatch.setenv("EDGARPIT_DB", str(db_path))
    at = AppTest.from_file(str(APP_PATH), default_timeout=30)
    at.run()

    assert not at.exception
    line = next(
        element.value
        for element in at.markdown
        if "<strong>revenue · Q 2026 Q1</strong>" in element.value
    )
    assert line.startswith("<div><strong>revenue · Q 2026 Q1</strong> · ")
    assert (
        '<a href="https://www.sec.gov/Archives/edgar/data/320193/'
        '000032019325000080/0000320193-25-000080-index.htm" '
        'target="_blank" rel="noopener noreferrer">filing index</a>'
    ) in line
