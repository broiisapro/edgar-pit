"""Tests for recording 404s as absent raw-cache rows (decision A-52).

An absent row has no body file: :meth:`RawCache.latest_status` tells a recorded
absence from a key that was never fetched, :meth:`RawCache.latest` never
returns a body older than a later absence, and a later real response supersedes
an absence. Old caches without absent rows keep their previous behaviour.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from edgarpit.config import Settings
from edgarpit.fetch import FetchReport, IssuerFetchReport
from edgarpit.rawcache import CacheStatus, RawCache
from edgarpit.rawcache import main as rawcache_main
from edgarpit.sec_client import SecClient, SecNotFound, header_url
from edgarpit.text.fetch import TextFetchReport

RY = "0001000275"
ACCESSION = "0001193125-23-285639"
INDEX_URL = (
    "https://www.sec.gov/Archives/edgar/data/1000275/000119312523285639/"
    "0001193125-23-285639-index-headers.html"
)
DOCUMENT_URL = "https://www.sec.gov/Archives/edgar/data/1000275/000119312523285639/exhibit99-1.htm"
FX_URL = "https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json"
STAMP_RE = re.compile(r"\d{8}T\d{6}\d{6}Z")


class _StubClient:
    """Context-manager stand-in for :class:`SecClient` that keeps its cache."""

    def __init__(self, *args: object, cache: RawCache | None = None, **kwargs: object) -> None:
        self.cache = cache

    def __enter__(self) -> _StubClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None


def test_absent_round_trip_writes_only_a_manifest_row(tmp_path: Path) -> None:
    cache = RawCache(tmp_path)

    cache.write_absent("filing_index", RY, ACCESSION, INDEX_URL, 404)

    rows = cache.manifest_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["absent"] is True
    assert row["endpoint"] == "filing_index"
    assert row["cik"] == RY
    assert row["key"] == ACCESSION
    assert row["url"] == INDEX_URL
    assert row["http_status"] == 404
    assert STAMP_RE.fullmatch(row["fetched_at"])
    assert not {"path", "sha256", "bytes"} & set(row)
    assert cache.latest_status("filing_index", RY, ACCESSION) is CacheStatus.ABSENT
    assert cache.latest("filing_index", RY, ACCESSION) is None
    assert cache.latest_status("filing_index", RY, "0001193125-23-000001") is CacheStatus.MISSING
    assert not (tmp_path / "raw" / "filing_index").exists()


def test_absent_rows_are_keyed_by_endpoint_cik_and_key(tmp_path: Path) -> None:
    cache = RawCache(tmp_path)
    present_key = f"{ACCESSION}__a.htm"
    other_key = f"{ACCESSION}__b.htm"
    cache.write_absent("documents", RY, present_key, DOCUMENT_URL, 404)

    assert cache.latest_status("documents", RY, present_key) is CacheStatus.ABSENT
    assert cache.latest_status("documents", RY, other_key) is CacheStatus.MISSING
    assert cache.latest_status("documents", "0000320193", present_key) is CacheStatus.MISSING
    assert cache.latest_status("filing_index", RY, present_key) is CacheStatus.MISSING

    cache.write_absent("fx", "", "FXUSDCAD", FX_URL, 404)
    assert cache.latest_status("fx", "_", "FXUSDCAD") is CacheStatus.ABSENT


def test_a_later_real_response_supersedes_an_absent_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stamps = iter(["20260101T000000000001Z", "20260101T000000000002Z"])
    monkeypatch.setattr("edgarpit.rawcache.utc_stamp", lambda: next(stamps))
    cache = RawCache(tmp_path)
    cache.write_absent("filing_index", RY, ACCESSION, INDEX_URL, 404)
    assert cache.latest_status("filing_index", RY, ACCESSION) is CacheStatus.ABSENT
    assert cache.latest("filing_index", RY, ACCESSION) is None

    cache.write(
        "filing_index",
        RY,
        ACCESSION,
        b"<html>real</html>",
        url=INDEX_URL,
        http_status=200,
    )

    assert cache.latest_status("filing_index", RY, ACCESSION) is CacheStatus.PRESENT
    assert cache.latest("filing_index", RY, ACCESSION) == b"<html>real</html>"
    report = cache.verify()
    assert report.ok
    assert report.checked == 2


def test_a_later_absent_row_hides_an_older_body(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stamps = iter(["20260101T000000000001Z", "20260101T000000000002Z"])
    monkeypatch.setattr("edgarpit.rawcache.utc_stamp", lambda: next(stamps))
    cache = RawCache(tmp_path)
    cache.write(
        "filing_index",
        RY,
        ACCESSION,
        b"<html>older</html>",
        url=INDEX_URL,
        http_status=200,
    )
    assert cache.latest_status("filing_index", RY, ACCESSION) is CacheStatus.PRESENT

    cache.write_absent("filing_index", RY, ACCESSION, INDEX_URL, 404)

    assert cache.latest_status("filing_index", RY, ACCESSION) is CacheStatus.ABSENT
    assert cache.latest("filing_index", RY, ACCESSION) is None
    assert cache.verify().ok


def test_same_stamp_ties_follow_manifest_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("edgarpit.rawcache.utc_stamp", lambda: "20260101T000000000000Z")
    absent_first = RawCache(tmp_path / "absent-first")
    absent_first.write_absent("filing_index", RY, ACCESSION, INDEX_URL, 404)
    absent_first.write(
        "filing_index", RY, ACCESSION, b"<html>new</html>", url=INDEX_URL, http_status=200
    )
    assert absent_first.latest_status("filing_index", RY, ACCESSION) is CacheStatus.PRESENT
    assert absent_first.latest("filing_index", RY, ACCESSION) == b"<html>new</html>"

    present_first = RawCache(tmp_path / "present-first")
    present_first.write(
        "filing_index", RY, ACCESSION, b"<html>old</html>", url=INDEX_URL, http_status=200
    )
    present_first.write_absent("filing_index", RY, ACCESSION, INDEX_URL, 404)
    assert present_first.latest_status("filing_index", RY, ACCESSION) is CacheStatus.ABSENT
    assert present_first.latest("filing_index", RY, ACCESSION) is None


def test_writes_after_a_read_update_the_loaded_index(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stamps = iter(["20260101T000000000001Z", "20260101T000000000002Z"])
    monkeypatch.setattr("edgarpit.rawcache.utc_stamp", lambda: next(stamps))
    url = header_url(RY, ACCESSION)
    cache = RawCache(tmp_path)
    assert cache.latest_status("headers", RY, ACCESSION) is CacheStatus.MISSING

    cache.write_absent("headers", RY, ACCESSION, url, 404)
    assert cache.latest_status("headers", RY, ACCESSION) is CacheStatus.ABSENT

    cache.write("headers", RY, ACCESSION, b"<SEC-HEADER>", url=url, http_status=200)
    assert cache.latest_status("headers", RY, ACCESSION) is CacheStatus.PRESENT
    assert cache.latest("headers", RY, ACCESSION) == b"<SEC-HEADER>"


def test_an_old_cache_without_absent_rows_reads_as_before(tmp_path: Path) -> None:
    cache = RawCache(tmp_path / "written")
    body = b'{"cik": "1000275"}'
    url = "https://data.sec.gov/submissions/CIK0001000275.json"
    cache.write("submissions", RY, "", body, url=url, http_status=200)

    rows = cache.manifest_rows()
    assert "absent" not in rows[0]
    assert "key" not in rows[0]
    assert cache.latest_status("submissions", RY) is CacheStatus.PRESENT
    assert cache.latest("submissions", RY) == body
    assert cache.latest_status("submissions", "0000320193") is CacheStatus.MISSING
    assert cache.verify().ok

    legacy = RawCache(tmp_path / "legacy")
    directory = legacy.raw_dir / "submissions" / RY
    directory.mkdir(parents=True)
    (directory / "20260101T000000000000Z.json").write_bytes(b"old body")
    assert legacy.latest_status("submissions", RY) is CacheStatus.PRESENT
    assert legacy.latest("submissions", RY) == b"old body"
    assert legacy.latest_status("submissions", "0000320193") is CacheStatus.MISSING


def test_verify_accepts_absent_rows_and_cli_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cache = RawCache(tmp_path)
    cache.write(
        "companyfacts",
        RY,
        "",
        b"{}",
        url="https://data.sec.gov/api/xbrl/companyfacts/CIK0001000275.json",
        http_status=200,
    )
    cache.write_absent("headers", RY, ACCESSION, header_url(RY, ACCESSION), 404)

    report = cache.verify()
    assert report.ok
    assert report.checked == 2
    assert report.missing == []
    assert report.mismatched == []
    assert report.unlisted == []
    assert report.inventory == {RY: {"companyfacts": 1, "headers": 1}}

    assert rawcache_main(["verify", str(tmp_path)]) == 0
    assert "manifest OK" in capsys.readouterr().out


def test_write_absent_validates_endpoint_and_documents_key(tmp_path: Path) -> None:
    cache = RawCache(tmp_path)
    with pytest.raises(ValueError, match="unknown cache endpoint"):
        cache.write_absent("nope", RY, "", INDEX_URL, 404)
    with pytest.raises(ValueError, match="needs a key with a file extension"):
        cache.write_absent("documents", RY, ACCESSION, INDEX_URL, 404)


def test_the_client_records_a_404_as_absent_and_does_not_retry(tmp_path: Path) -> None:
    cache = RawCache(tmp_path)
    url = header_url(RY, ACCESSION)
    client = SecClient(
        Settings(sec_user_agent="Test User test@example.com"),
        cache=cache,
        clock=lambda: 0.0,
        sleep=lambda _seconds: None,
    )
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(url).mock(return_value=httpx.Response(404))
        with pytest.raises(SecNotFound):
            client.get_text(url)

    assert route.call_count == 1
    assert cache.latest_status("headers", RY, ACCESSION) is CacheStatus.ABSENT
    row = cache.manifest_rows()[0]
    assert row["absent"] is True
    assert row["http_status"] == 404
    assert not {"path", "sha256", "bytes"} & set(row)
    assert cache.verify().ok


def test_fetch_cli_recheck_absent_flag_and_known_missing_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from edgarpit.cli import app

    runner = CliRunner()
    universe = tmp_path / "universe.csv"
    universe.write_text(
        "ticker,cik,name,country,filer_type\nRY,0001000275,ROYAL BANK OF CANADA,CA,40-F\n",
        encoding="utf-8",
    )
    seen: dict[str, Any] = {}

    def fake_fetch(*args: object, **kwargs: Any) -> FetchReport:
        seen.update(kwargs)
        report = FetchReport(elapsed_seconds=0.5)
        report.issuers.append(
            IssuerFetchReport(
                cik=RY,
                ticker="RY",
                headers_fetched=1,
                headers_cached=2,
                headers_404=[ACCESSION],
                headers_known_missing=3,
                requests=4,
            )
        )
        return report

    def fake_recheck(*args: object, **kwargs: Any) -> FetchReport:
        seen["recheck"] = True
        return fake_fetch(*args, **kwargs)

    monkeypatch.setattr("edgarpit.cli.SecClient", _StubClient)
    monkeypatch.setattr("edgarpit.cli.fetch_universe", fake_fetch)
    monkeypatch.setattr("edgarpit.cli.fetch_universe_rechecking_absent", fake_recheck)
    result = runner.invoke(
        app,
        [
            "fetch",
            "--universe",
            str(universe),
            "--out",
            str(tmp_path / "raw"),
            "--recheck-absent",
        ],
    )
    assert result.exit_code == 0, result.output
    assert seen["recheck"] is True
    assert "headers 1 fetched, 2 cached, 1 not found this run, 3 known missing" in result.stdout

    seen.clear()
    default = runner.invoke(
        app, ["fetch", "--universe", str(universe), "--out", str(tmp_path / "raw")]
    )
    assert default.exit_code == 0, default.output
    assert "recheck" not in seen


def test_fetch_text_cli_recheck_absent_flag_and_known_missing_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from edgarpit.cli import app

    runner = CliRunner()
    monkeypatch.setenv("SEC_USER_AGENT", "Test User test@example.com")
    seen: dict[str, Any] = {}

    def fake_fetch_text(
        db: Path,
        data_dir: Path,
        items: list[str],
        *,
        limit: int | None = None,
        client: Any = None,
        **kwargs: Any,
    ) -> TextFetchReport:
        seen.update(
            db=Path(db),
            data=Path(data_dir),
            items=list(items),
            limit=limit,
            cache_root=None if client is None else client.cache.root,
            **kwargs,
        )
        return TextFetchReport(
            filings=3,
            indexes_fetched=0,
            documents_fetched=0,
            already_cached=5,
            failed=("missing-key",),
            known_missing=2,
        )

    monkeypatch.setattr("edgarpit.cli.SecClient", _StubClient)
    monkeypatch.setattr("edgarpit.cli.fetch_text_documents", fake_fetch_text)
    data = tmp_path / "cache"
    result = runner.invoke(
        app,
        [
            "fetch-text",
            "--db",
            str(tmp_path / "edgarpit.duckdb"),
            "--items",
            "2.02",
            "--data",
            str(data),
            "--recheck-absent",
        ],
    )
    assert result.exit_code == 0, result.output
    assert seen["recheck_absent"] is True
    assert "known missing: 2" in result.stdout
    assert "failed: 1 (not found this run)" in result.stdout
    assert "  not found: missing-key" in result.stderr

    seen.clear()
    default = runner.invoke(
        app,
        [
            "fetch-text",
            "--db",
            str(tmp_path / "edgarpit.duckdb"),
            "--items",
            "2.02",
            "--data",
            str(data),
        ],
    )
    assert default.exit_code == 0, default.output
    assert "recheck_absent" not in seen
