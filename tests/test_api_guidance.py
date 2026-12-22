"""REST surface for forward guidance (decision A-50)."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import doubles
import pit_tables
import pytest
from fastapi.testclient import TestClient

from api.main import app
from edgarpit import query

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


def build_phase3_db(path: Path) -> Path:
    con = doubles.build_phase3_db(guidance=doubles.guidance_frame(ROWS), path=path)
    con.close()
    return path


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return build_phase3_db(tmp_path / "phase3.duckdb")


@pytest.fixture
def client(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("EDGARPIT_DB", str(db_path))
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def v1_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    path = tmp_path / "v1.duckdb"
    pit_tables.build_pit_db(path=path).close()
    monkeypatch.setenv("EDGARPIT_DB", str(path))
    with TestClient(app) as test_client:
        yield test_client


def get_json(client: TestClient, **params: Any) -> list[dict[str, Any]]:
    response = client.get("/guidance", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_guidance_returns_latest_rows_without_lookahead(client: TestClient) -> None:
    before = get_json(client, ticker="AAPL", asof="2025-10-30T20:04:59Z")
    at_first = get_json(client, ticker="aapl", asof="2025-10-30T20:05:00Z")
    raised = get_json(client, ticker=AAPL_CIK, asof="2026-02-01T00:00:00Z")

    assert before == []
    assert [row["metric"] for row in at_first] == ["gross_margin", "revenue"]
    first = at_first[1]
    assert first["ticker"] == "AAPL"
    assert first["low"] == 105_000_000_000.0
    assert first["high"] == 110_000_000_000.0
    assert first["unit"] == "USD"
    assert first["currency"] == "USD"
    assert first["basis"] == "gaap"
    assert first["metric_text"] == "total revenue"
    assert first["qualifier"] == "range"
    assert first["source"] == "llm"
    assert first["extractor_version"] == "prompt-v1"
    assert first["item_no"] == 1
    assert first["acceptance_ts"] == "2025-10-30T20:05:00Z"
    assert first["document"] == "a8kexhibit991.htm"
    assert first["evidence"] == REVENUE_EVIDENCE
    assert at_first[0]["unit"] == "percent"
    assert at_first[0]["currency"] is None
    assert at_first[0]["low"] == 46.5

    after_raise = {row["metric"]: row for row in raised}
    assert after_raise["revenue"]["low"] == 110_000_000_000.0
    assert after_raise["revenue"]["high"] == 115_000_000_000.0
    assert after_raise["revenue"]["accession"] == A2
    assert after_raise["revenue"]["evidence"] == RAISED_EVIDENCE
    assert after_raise["revenue"]["acceptance_ts"] == "2026-01-29T21:30:00Z"


def test_guidance_filters_and_identifier_errors(client: TestClient) -> None:
    margin = get_json(client, cik=AAPL_CIK, asof="2026-02-01T00:00:00Z", metric="gross_margin")
    regex = get_json(
        client,
        ticker="RY",
        asof="2026-02-01T00:00:00Z",
        source="regex",
    )
    llm_ry = get_json(client, ticker="RY", asof="2026-02-01T00:00:00Z")

    assert [row["metric"] for row in margin] == ["gross_margin"]
    assert len(regex) == 1
    assert regex[0]["source"] == "regex"
    assert regex[0]["unit"] == "CAD/shares"
    assert regex[0]["currency"] == "CAD"
    assert regex[0]["basis"] == "non_gaap"
    assert llm_ry == []

    assert (
        client.get(
            "/guidance", params={"ticker": "ZZZZ", "asof": "2026-02-01T00:00:00Z"}
        ).status_code
        == 404
    )
    assert client.get("/guidance", params={"asof": "2026-02-01T00:00:00Z"}).status_code == 422
    assert (
        client.get(
            "/guidance",
            params={"ticker": "AAPL", "cik": AAPL_CIK, "asof": "2026-02-01T00:00:00Z"},
        ).status_code
        == 422
    )
    assert (
        client.get(
            "/guidance", params={"cik": "not-digits", "asof": "2026-02-01T00:00:00Z"}
        ).status_code
        == 422
    )


@pytest.mark.parametrize("asof", ["2026-02-01T00:00:00", "not-a-timestamp", "2026-02-30T00:00:00Z"])
def test_guidance_rejects_naive_or_malformed_asof(client: TestClient, asof: str) -> None:
    response = client.get("/guidance", params={"ticker": "AAPL", "asof": asof})

    assert response.status_code == 422


def test_guidance_rejects_unknown_source(client: TestClient) -> None:
    response = client.get(
        "/guidance",
        params={"ticker": "AAPL", "asof": "2026-02-01T00:00:00Z", "source": "human"},
    )

    assert response.status_code == 422


def test_database_without_guidance_answers_501(v1_client: TestClient) -> None:
    response = v1_client.get("/guidance", params={"ticker": "AAPL", "asof": "2026-02-01T00:00:00Z"})

    assert response.status_code == 501
    assert "main.guidance_pit" in response.json()["detail"]
    assert v1_client.get("/health").status_code == 200


def test_guidance_response_model_mirrors_the_query_dataclass() -> None:
    schemas = app.openapi()["components"]["schemas"]

    assert tuple(schemas["GuidanceResponse"]["properties"]) == tuple(
        field.name for field in dataclasses.fields(query.GuidanceResult)
    )


def test_openapi_documents_the_guidance_surface(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    operation = schema["paths"]["/guidance"]["get"]

    assert operation["summary"]
    parameters = {parameter["name"]: parameter for parameter in operation["parameters"]}
    assert set(parameters) == {"asof", "ticker", "cik", "metric", "source"}
    for parameter in parameters.values():
        assert parameter["description"]
    assert "200" in operation["responses"]
    assert client.get("/docs").status_code == 200
