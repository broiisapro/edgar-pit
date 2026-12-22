"""The body of the ``edgarpit guidance`` command (decision A-50).

The CLI registration in :mod:`edgarpit.cli` parses the final flags and calls
:func:`run_guidance_query`; the body is implemented against ``query.guidance``
so the registration never changes again.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import typer

from edgarpit import query
from edgarpit.query import GuidanceResult


def _iso_ts(value: datetime) -> str:
    """Format an aware UTC timestamp as ISO-8601 with a ``Z`` suffix."""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _format_bound(value: float | None) -> str:
    """Format a guidance bound as a compact number, or an empty string for null."""
    if value is None:
        return ""
    return str(int(value)) if value.is_integer() else repr(value)


def _guidance_payload(row: GuidanceResult) -> dict[str, Any]:
    """Return the JSON-serialisable object for one guidance row."""
    return {
        "cik": row.cik,
        "ticker": row.ticker,
        "accession": row.accession,
        "document": row.document,
        "acceptance_ts": _iso_ts(row.acceptance_ts),
        "ts_imputed": row.ts_imputed,
        "source": row.source,
        "extractor_version": row.extractor_version,
        "item_no": row.item_no,
        "metric": row.metric,
        "metric_text": row.metric_text,
        "basis": row.basis,
        "period_type": row.period_type,
        "fiscal_year": row.fiscal_year,
        "fiscal_quarter": row.fiscal_quarter,
        "low": row.low,
        "high": row.high,
        "qualifier": row.qualifier,
        "unit": row.unit,
        "currency": row.currency,
        "evidence": row.evidence,
    }


def run_guidance_query(
    db: Path,
    *,
    cik: str | None,
    ticker: str | None,
    asof_ts: str,
    metric: str | None = None,
    source: Literal["llm", "regex"] = "llm",
    json_output: bool = False,
) -> None:
    """Print the guidance known for one issuer at ``asof_ts``.

    ``db`` is the DuckDB database holding ``main.guidance_pit``; exactly one of
    ``cik`` (digits, zero-padded) or ``ticker`` identifies the issuer;
    ``asof_ts`` is a timezone-aware ISO-8601 timestamp at or after which
    nothing is returned; ``metric`` optionally filters to one A-45 metric;
    ``source`` selects ``llm`` or ``regex`` guidance. Text output prints each
    latest guidance item per ``(metric, period_type, fiscal_year,
    fiscal_quarter)`` with its bounds, unit, qualifier, evidence, accession and
    acceptance time; ``json_output`` prints the same rows as a JSON array.
    Raises ``ValueError`` for malformed flags or a naive timestamp (the CLI
    maps it to exit 2), ``LookupError`` for an unknown issuer or when no
    guidance is known at ``asof_ts``, and :class:`edgarpit.query.MissingTableError`
    when the database has no ``main.guidance_pit``.
    """
    if (cik is None) == (ticker is None):
        raise ValueError("exactly one of --cik or --ticker is required")
    identifier = cik if cik is not None else ticker
    assert identifier is not None
    if source not in ("llm", "regex"):
        raise ValueError(f"source must be 'llm' or 'regex'; got {source!r}")
    rows = query.guidance(
        identifier,
        asof_ts,
        metric=metric,
        source=source,
        db=db,
    )
    if not rows:
        raise LookupError(f"no {source} guidance known for {identifier} at {asof_ts}")
    if json_output:
        typer.echo(json.dumps([_guidance_payload(row) for row in rows], ensure_ascii=False))
        return
    for index, row in enumerate(rows):
        if index:
            typer.echo("")
        period = f"{row.period_type} {row.fiscal_year}"
        if row.period_type == "Q":
            period += f" Q{row.fiscal_quarter}"
        typer.echo(f"metric: {row.metric}")
        typer.echo(f"metric_text: {row.metric_text}")
        typer.echo(f"basis: {row.basis}")
        typer.echo(f"period: {period}")
        typer.echo(f"low: {_format_bound(row.low)}")
        typer.echo(f"high: {_format_bound(row.high)}")
        typer.echo(f"unit: {row.unit}")
        typer.echo(f"qualifier: {row.qualifier}")
        typer.echo(f"evidence: {row.evidence}")
        typer.echo(f"source: {row.source}")
        typer.echo(f"accession: {row.accession}")
        typer.echo(f"document: {row.document}")
        typer.echo(f"acceptance_ts: {_iso_ts(row.acceptance_ts)}")
