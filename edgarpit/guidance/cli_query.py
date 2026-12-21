"""The body of the ``edgarpit guidance`` command (decision A-50).

The CLI registration in :mod:`edgarpit.cli` parses the final flags and calls
:func:`run_guidance_query`; the body is implemented against ``query.guidance``
so the registration never changes again.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal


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
    maps it to exit 2) and ``LookupError`` for an unknown issuer or missing
    table; raises ``NotImplementedError`` until implemented.
    """
    raise NotImplementedError("run_guidance_query is not implemented yet")
