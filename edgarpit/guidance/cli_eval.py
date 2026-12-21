"""The body of the ``edgarpit eval-guidance`` command (decision A-49).

The CLI registration in :mod:`edgarpit.cli` parses the final flags and calls
:func:`run_eval`; the body is implemented separately. The command replays
recorded LLM responses from the fixture root and never makes a live provider
call.
"""

from __future__ import annotations

import csv
import subprocess
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

import polars as pl

from edgarpit.config import Settings
from edgarpit.guidance import evaluate, llm_extract, regex_extract
from edgarpit.guidance.evaluate import EvalReport, GoldDoc, GoldItem
from edgarpit.guidance.llm_extract import DocContext
from edgarpit.llm import provider as llm_provider
from edgarpit.rawcache import MANIFEST_NAME, RawCache

_SAMPLE_NAME = "sample.csv"
_FALLBACK_ACCEPTANCE = datetime(1970, 1, 1, tzinfo=UTC)
_FALLBACK_DOCUMENT_DATE = date(1970, 1, 1)
_FALLBACK_FISCAL_YEAR_END_MONTH = 12
_BOOTSTRAP_SEED = 0
_BOOTSTRAP_RESAMPLES = 1000


@dataclass(frozen=True)
class _DocMeta:
    """Filing metadata needed to build a :class:`DocContext` during evaluation."""

    acceptance_ts: datetime
    fiscal_year_end_month: int
    document_date: date
    ts_imputed: bool = False


class _RawDirCache(RawCache):
    """A raw cache whose raw directory is the given path itself.

    Fixture roots may not be named ``raw`` while still containing ``llm/`` and
    ``manifest.jsonl`` directly; this adapter makes :meth:`RawCache.latest`
    read from that directory without changing the cache layout.
    """

    def __init__(self, raw_dir: Path) -> None:
        super().__init__(raw_dir.parent)
        self._explicit_raw_dir = raw_dir

    @property
    def raw_dir(self) -> Path:
        return self._explicit_raw_dir

    @property
    def manifest_path(self) -> Path:
        return self._explicit_raw_dir / MANIFEST_NAME


def _parse_utc(text: str, *, where: str) -> datetime:
    """Parse a timezone-aware ISO-8601 timestamp and return it in UTC."""
    value = text.strip()
    if not value:
        raise ValueError(f"{where}: acceptance_ts is empty")
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"{where}: invalid acceptance_ts {text!r}") from error
    if parsed.tzinfo is None:
        raise ValueError(f"{where}: acceptance_ts must include a timezone: {text!r}")
    return parsed.astimezone(UTC)


def _sample_path(gold: Path, docs: Path) -> Path | None:
    """Return the sample CSV next to ``gold`` or ``docs`` when one exists."""
    for candidate in (gold.parent / _SAMPLE_NAME, docs.parent / _SAMPLE_NAME):
        if candidate.is_file():
            return candidate
    return None


def _load_sample_metadata(gold: Path, docs: Path) -> dict[tuple[str, str], _DocMeta]:
    """Load filing metadata keyed by ``(accession, document)`` from ``sample.csv``.

    The sample CSV beside the gold file (or beside the docs directory) carries
    the acceptance time, fiscal year-end month and document date that
    :class:`DocContext` needs. Returns an empty mapping when no sample CSV is
    present. Raises ``ValueError`` for a malformed metadata row.
    """
    path = _sample_path(gold, docs)
    if path is None:
        return {}
    metadata: dict[tuple[str, str], _DocMeta] = {}
    with path.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            accession = (row.get("accession") or "").strip()
            document = (row.get("document") or "").strip()
            if not accession or not document:
                continue
            where = f"{path}: {accession}__{document}"
            acceptance = _parse_utc(row.get("acceptance_ts") or "", where=where)
            try:
                month = int((row.get("fiscal_year_end_month") or "").strip())
            except ValueError as error:
                raise ValueError(f"{where}: invalid fiscal_year_end_month") from error
            if not 1 <= month <= 12:
                raise ValueError(f"{where}: fiscal_year_end_month must be 1-12; got {month}")
            try:
                document_date = date.fromisoformat((row.get("document_date") or "").strip())
            except ValueError as error:
                raise ValueError(f"{where}: invalid document_date") from error
            imputed_text = (row.get("ts_imputed") or "").strip().lower()
            metadata[(accession, document)] = _DocMeta(
                acceptance_ts=acceptance,
                fiscal_year_end_month=month,
                document_date=document_date,
                ts_imputed=imputed_text in {"1", "true", "yes"},
            )
    return metadata


def _context(doc: GoldDoc, metadata: dict[tuple[str, str], _DocMeta]) -> DocContext:
    """Build the extraction context for ``doc`` from sample metadata."""
    meta = metadata.get((doc.accession, doc.document))
    if meta is None:
        meta = _DocMeta(
            acceptance_ts=_FALLBACK_ACCEPTANCE,
            fiscal_year_end_month=_FALLBACK_FISCAL_YEAR_END_MONTH,
            document_date=_FALLBACK_DOCUMENT_DATE,
        )
    return DocContext(
        cik=doc.cik,
        accession=doc.accession,
        document=doc.document,
        acceptance_ts=meta.acceptance_ts,
        ts_imputed=meta.ts_imputed,
        fiscal_year_end_month=meta.fiscal_year_end_month,
        document_date=meta.document_date,
    )


def _document_text(docs: Path, doc: GoldDoc) -> str:
    """Read the cleaned text file of ``doc`` from ``docs``."""
    path = docs / f"{doc.accession}__{doc.document}.txt"
    return path.read_text(encoding="utf-8")


def _frame_items(frame: pl.DataFrame) -> list[GoldItem]:
    """Convert a ``GuidanceSchema`` frame into evaluation items."""
    items: list[GoldItem] = []
    for row in frame.iter_rows(named=True):
        low = row["low"]
        high = row["high"]
        quarter = row["fiscal_quarter"]
        currency = row["currency"]
        items.append(
            GoldItem(
                metric=str(row["metric"]),
                metric_text=str(row["metric_text"]),
                basis=str(row["basis"]),
                period_type=str(row["period_type"]),
                fiscal_year=int(row["fiscal_year"]),
                fiscal_quarter=None if quarter is None else int(quarter),
                low=None if low is None else float(low),
                high=None if high is None else float(high),
                qualifier=str(row["qualifier"]),
                unit=str(row["unit"]),
                currency=None if currency is None else str(currency),
                evidence=str(row["evidence"]),
            )
        )
    return items


def _predict_regex(
    gold_docs: list[GoldDoc],
    docs: Path,
    metadata: dict[tuple[str, str], _DocMeta],
) -> dict[tuple[str, str], list[GoldItem]]:
    """Run the deterministic regex baseline over the selected documents."""
    predictions: dict[tuple[str, str], list[GoldItem]] = {}
    for doc in gold_docs:
        text = _document_text(docs, doc)
        ctx = _context(doc, metadata)
        frame = regex_extract.extract_regex(text, ctx)
        predictions[(doc.accession, doc.document)] = _frame_items(frame)
    return predictions


def _open_recorded_cache(recorded: Path) -> RawCache:
    """Open the recorded-response fixture directory as a raw cache.

    ``--recorded`` points at the directory that directly contains ``llm/`` and
    its manifest (for example ``tests/fixtures/guidance/raw``); a cache root
    whose ``raw/llm`` child holds the recordings is also accepted.
    """
    if not recorded.exists():
        raise FileNotFoundError(f"recorded responses directory not found: {recorded}")
    if not recorded.is_dir():
        raise NotADirectoryError(f"recorded responses path is not a directory: {recorded}")
    if (recorded / "raw" / "llm").is_dir():
        return RawCache(recorded)
    if recorded.name == "raw":
        return RawCache(recorded.parent)
    return _RawDirCache(recorded)


def _predict_llm(
    gold_docs: list[GoldDoc],
    docs: Path,
    metadata: dict[tuple[str, str], _DocMeta],
    recorded: Path,
) -> dict[tuple[str, str], list[GoldItem]]:
    """Replay recorded LLM responses from ``recorded`` over the selected documents."""
    cache = _open_recorded_cache(recorded)
    settings = Settings()
    provider = llm_provider.LLMProvider(settings, cache=cache, mode="recorded")
    predictions: dict[tuple[str, str], list[GoldItem]] = {}
    for doc in gold_docs:
        text = _document_text(docs, doc)
        ctx = _context(doc, metadata)
        frame, _stats = llm_extract.extract_llm(text, ctx, provider)
        predictions[(doc.accession, doc.document)] = _frame_items(frame)
    return predictions


def _evaluate_source(
    source: Literal["llm", "regex"],
    predictions: dict[tuple[str, str], list[GoldItem]],
    gold_docs: list[GoldDoc],
) -> evaluate.SourceMetrics:
    """Score one source and attach its name and extractor version."""
    report = evaluate.score(
        predictions,
        gold_docs,
        seed=_BOOTSTRAP_SEED,
        resamples=_BOOTSTRAP_RESAMPLES,
    )
    base = report.sources["pred"]
    version = llm_extract.PROMPT_VERSION if source == "llm" else regex_extract.REGEX_VERSION
    return replace(base, source=source, extractor_version=version)


def _git_sha() -> str | None:
    """Return the current repository commit SHA, or ``None`` when unavailable."""
    repo_root = Path(__file__).resolve().parents[2]
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    sha = completed.stdout.strip()
    return sha or None


def run_eval(
    gold: Path,
    docs: Path,
    *,
    source: Literal["llm", "regex", "both"],
    split: Literal["dev", "test"] = "dev",
    final: bool = False,
    recorded: Path | None = None,
    out: Path | None = None,
) -> None:
    """Evaluate extraction sources against the gold set and write the report.

    ``gold`` is the gold JSONL file, ``docs`` the directory of cleaned text
    files, and ``source`` one of ``llm``, ``regex`` or ``both``. ``split``
    selects the ``dev`` (default) or ``test`` documents; evaluating ``test``
    without ``final=True`` is refused with ``ValueError`` (the CLI maps it to
    exit 2), and ``final`` records the run's prompt/pattern version, time and
    git SHA in the output. ``recorded`` is the fixture root holding recorded
    LLM responses (required for the LLM source; read-only replay, never a live
    call); ``out`` is the output directory (default ``reports/``). Writes
    ``guidance-eval.json`` and ``guidance-eval.md`` there. Raises ``ValueError``
    for a refused or malformed invocation, ``OSError``/``LookupError`` for
    missing inputs.
    """
    if source not in ("llm", "regex", "both"):
        raise ValueError(f"source must be llm, regex or both; got {source!r}")
    if split not in ("dev", "test"):
        raise ValueError(f"split must be dev or test; got {split!r}")
    if split == "test" and not final:
        raise ValueError("refusing to evaluate --split test without --final")
    if source in ("llm", "both") and recorded is None:
        raise ValueError("--recorded DIR is required for the llm source")
    if not Path(docs).is_dir():
        raise FileNotFoundError(f"docs directory not found: {docs}")

    gold_docs = evaluate.load_gold(gold)
    selected = [doc for doc in gold_docs if doc.split == split]
    metadata = _load_sample_metadata(gold, docs)
    results: dict[str, evaluate.SourceMetrics] = {}
    if source in ("llm", "both"):
        assert recorded is not None  # validated above
        llm_predictions = _predict_llm(selected, docs, metadata, recorded)
        results["llm"] = _evaluate_source("llm", llm_predictions, selected)
    if source in ("regex", "both"):
        regex_predictions = _predict_regex(selected, docs, metadata)
        results["regex"] = _evaluate_source("regex", regex_predictions, selected)

    run_info: dict[str, Any] | None = None
    if final:
        run_info = {
            "timestamp": datetime.now(UTC)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z"),
            "git_sha": _git_sha(),
            "prompt_version": llm_extract.PROMPT_VERSION,
            "regex_version": regex_extract.REGEX_VERSION,
        }
    report = EvalReport(
        results,
        split=split,
        seed=_BOOTSTRAP_SEED,
        resamples=_BOOTSTRAP_RESAMPLES,
        final=final,
        run=run_info,
    )
    out_dir = Path("reports") if out is None else Path(out)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "guidance-eval.json").write_text(report.to_json(), encoding="utf-8")
    (out_dir / "guidance-eval.md").write_text(report.to_markdown(), encoding="utf-8")
