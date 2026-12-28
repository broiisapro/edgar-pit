"""Reference-set loading, item matching and evaluation metrics (decisions A-48, A-49).

The labels are a reference set produced by an LLM annotator (a different model
from the extractor under evaluation) and not reviewed by a person. A
:class:`GoldItem` is one item in the reference set in the A-45 content shape
(without the extractor bookkeeping columns), and a :class:`GoldDoc` is one
reference-set press release: its identifiers (accession, document, CIK, ticker,
dev/test split), whether the reference set records guidance, its items and
notes. Matching is one-to-one on ``(metric, period_type, fiscal_year,
fiscal_quarter)``, greedy by evidence overlap; ``score`` reports per-source
precision, recall and F1, per-field exact-match rates over matched pairs,
document-level guidance-presence agreement and bootstrap 95 % intervals over
documents.
"""

from __future__ import annotations

import json
import math
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from edgarpit.schemas import (
    GUIDANCE_BASES,
    GUIDANCE_CURRENCIES,
    GUIDANCE_METRICS,
    GUIDANCE_PERIOD_TYPES,
    GUIDANCE_QUALIFIERS,
    GUIDANCE_UNITS,
)

_ACCESSION_RE = re.compile(r"^\d{10}-\d{2}-\d{6}$")
_CIK_RE = re.compile(r"^\d{10}$")
_TOKEN_RE = re.compile(r"[a-z0-9]+")

#: Fields compared over matched pairs, in the A-45 content shape order.
_FIELDS = (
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
)
_SPLITS = ("dev", "test")
_REL_TOL = 0.005
_BOOTSTRAP_METRICS = ("precision", "recall", "f1", "guidance_present_accuracy")
_ERROR_KINDS = (
    "missed_item",
    "spurious_item",
    "wrong_period",
    "wrong_scale",
    "wrong_basis",
)


@dataclass(frozen=True)
class GoldItem:
    """One item in the reference set from ``gold.jsonl``.

    ``metric_text`` is the document's own label, ``metric`` the canonical A-45
    metric, ``basis`` the accounting basis, ``period_type`` ``FY`` or ``Q``
    with ``fiscal_year`` and ``fiscal_quarter`` (null for ``FY``), ``low`` and
    ``high`` the bounds in whole units or percent points (null for an open
    end), ``qualifier`` the wording, ``unit`` the A-45 unit, ``currency``
    ``USD``/``CAD`` or null for percent, and ``evidence`` the verbatim
    supporting sentence.
    """

    metric: str
    metric_text: str
    basis: str
    period_type: str
    fiscal_year: int
    fiscal_quarter: int | None
    low: float | None
    high: float | None
    qualifier: str
    unit: str
    currency: str | None
    evidence: str


@dataclass(frozen=True)
class GoldDoc:
    """One reference-set press release from ``gold.jsonl``.

    ``accession``, ``document``, ``cik``, ``ticker`` and ``split`` (``dev`` or
    ``test``) identify the document; ``has_guidance`` states whether the
    reference set records any guidance in it, ``items`` holds its reference
    items in document order and ``notes`` any free-text remark (empty when
    none).
    """

    accession: str
    document: str
    cik: str
    ticker: str
    split: str
    has_guidance: bool
    items: tuple[GoldItem, ...]
    notes: str = ""


@dataclass(frozen=True)
class SourceMetrics:
    """Metrics for one extraction source over the scored documents.

    ``documents`` is the number of scored gold documents, ``predicted_items``
    and ``gold_items`` the item totals on those documents, and ``matched`` the
    one-to-one true positives. ``precision``, ``recall`` and ``f1`` are item
    scores (0.0 when the denominator is zero); ``field_exact`` maps each A-45
    content field to its exact-match rate over matched pairs, with
    ``field_correct`` the corresponding correct counts. ``guidance_present_correct``
    and ``guidance_present_accuracy`` score whether a document has any predicted
    item against ``has_guidance``; that score is guidance-presence agreement
    with the reference labels (the attribute and JSON key keep the older
    ``accuracy`` name). ``intervals`` maps each metric to its bootstrap 95 %
    interval (``None`` when no resample could be computed) and ``confusion``
    counts the error kinds, most common first. ``extractor_version`` names the
    prompt or pattern-set version when known.
    """

    source: str
    documents: int
    predicted_items: int
    gold_items: int
    matched: int
    precision: float
    recall: float
    f1: float
    field_exact: Mapping[str, float]
    field_correct: Mapping[str, int]
    guidance_present_correct: int
    guidance_present_accuracy: float
    intervals: Mapping[str, tuple[float, float] | None]
    confusion: Mapping[str, int]
    extractor_version: str | None = None


def _float_json(value: float | None) -> float | None:
    """Return ``value`` for JSON output, spelling non-finite numbers as null."""
    if value is None or not math.isfinite(value):
        return None
    return value


def _interval_json(
    interval: tuple[float, float] | None,
) -> list[float | None] | None:
    """Return a bootstrap interval as a JSON list, or null when unavailable."""
    if interval is None:
        return None
    return [_float_json(interval[0]), _float_json(interval[1])]


class EvalReport:
    """Result of :func:`score`: metrics, intervals and error summaries.

    ``to_json`` returns the report as JSON text and ``to_markdown`` returns the
    human-readable tables; both are deterministic for the same report. The
    report holds one or more :class:`SourceMetrics` under ``sources`` (a
    :func:`score` call uses the single source name ``pred``; ``run_eval`` uses
    ``llm``/``regex``). For a single-source report the same headline values are
    also exposed as properties and at the top level of the JSON object.
    """

    def __init__(
        self,
        sources: Mapping[str, SourceMetrics],
        *,
        split: str | None = None,
        seed: int = 0,
        resamples: int = 1000,
        final: bool = False,
        run: Mapping[str, Any] | None = None,
    ) -> None:
        self.sources: dict[str, SourceMetrics] = dict(sources)
        self.split = split
        self.seed = seed
        self.resamples = resamples
        self.final = final
        self.run: dict[str, Any] = dict(run) if run is not None else {}

    def _primary(self) -> SourceMetrics:
        """Return the first source's metrics, or raise when there are none."""
        if not self.sources:
            raise LookupError("evaluation report has no sources")
        return next(iter(self.sources.values()))

    @property
    def precision(self) -> float:
        """Item precision of the report's single source."""
        return self._primary().precision

    @property
    def recall(self) -> float:
        """Item recall of the report's single source."""
        return self._primary().recall

    @property
    def f1(self) -> float:
        """Item F1 of the report's single source."""
        return self._primary().f1

    @property
    def field_exact(self) -> Mapping[str, float]:
        """Per-field exact-match rates of the report's single source."""
        return self._primary().field_exact

    @property
    def guidance_present_accuracy(self) -> float:
        """Document-level guidance-presence agreement of the report's single source."""
        return self._primary().guidance_present_accuracy

    @property
    def intervals(self) -> Mapping[str, tuple[float, float] | None]:
        """Bootstrap 95 % intervals of the report's single source."""
        return self._primary().intervals

    @property
    def confusion(self) -> Mapping[str, int]:
        """Error-kind counts of the report's single source."""
        return self._primary().confusion

    @property
    def errors(self) -> Mapping[str, int]:
        """Alias of :attr:`confusion`."""
        return self._primary().confusion

    @property
    def matched(self) -> int:
        """Number of matched predicted/gold pairs of the report's single source."""
        return self._primary().matched

    @property
    def predicted_items(self) -> int:
        """Number of predicted items of the report's single source."""
        return self._primary().predicted_items

    @property
    def gold_items(self) -> int:
        """Number of gold items of the report's single source."""
        return self._primary().gold_items

    @property
    def documents(self) -> int:
        """Number of scored documents of the report's single source."""
        return self._primary().documents

    def _source_to_dict(self, result: SourceMetrics) -> dict[str, Any]:
        """Return one source's metrics as a JSON-ready mapping."""
        return {
            "source": result.source,
            "extractor_version": result.extractor_version,
            "documents": result.documents,
            "predicted_items": result.predicted_items,
            "gold_items": result.gold_items,
            "matched": result.matched,
            "spurious_items": result.predicted_items - result.matched,
            "missed_items": result.gold_items - result.matched,
            "precision": result.precision,
            "recall": result.recall,
            "f1": result.f1,
            "field_exact": {
                field: result.field_exact[field] for field in _FIELDS if field in result.field_exact
            },
            "field_exact_counts": {
                field: {"correct": result.field_correct[field], "total": result.matched}
                for field in _FIELDS
                if field in result.field_correct
            },
            "guidance_present_correct": result.guidance_present_correct,
            "guidance_present_accuracy": result.guidance_present_accuracy,
            "intervals": {
                metric: _interval_json(result.intervals.get(metric))
                for metric in _BOOTSTRAP_METRICS
            },
            "confusion": {kind: result.confusion.get(kind, 0) for kind in result.confusion},
        }

    def to_dict(self) -> dict[str, Any]:
        """Return the report as a deterministic JSON-ready dictionary.

        Top-level keys are ``split``, ``seed``, ``resamples``, ``final``,
        ``run`` (only for a final run: timestamp, git SHA and versions),
        ``sources`` (one object per source) and, when there is exactly one
        source, flat copies of its precision, recall, F1, field exact-match
        rates, guidance-presence agreement, intervals and confusion counts.
        """
        payload: dict[str, Any] = {
            "split": self.split,
            "seed": self.seed,
            "resamples": self.resamples,
            "final": self.final,
        }
        if self.run:
            payload["run"] = dict(self.run)
        payload["sources"] = {
            name: self._source_to_dict(result) for name, result in self.sources.items()
        }
        if len(self.sources) == 1:
            result = self._primary()
            payload["precision"] = result.precision
            payload["recall"] = result.recall
            payload["f1"] = result.f1
            payload["field_exact"] = {
                field: result.field_exact[field] for field in _FIELDS if field in result.field_exact
            }
            payload["guidance_present_accuracy"] = result.guidance_present_accuracy
            payload["intervals"] = {
                metric: _interval_json(result.intervals.get(metric))
                for metric in _BOOTSTRAP_METRICS
            }
            payload["confusion"] = {
                kind: result.confusion.get(kind, 0) for kind in result.confusion
            }
        return payload

    def to_json(self) -> str:
        """Return the evaluation report serialised as JSON text."""
        return json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n"

    @staticmethod
    def _format_ci(value: float, interval: tuple[float, float] | None) -> str:
        """Format a point estimate with its 95 % interval."""
        if interval is None:
            return f"{value:.3f} (n/a)"
        low, high = interval
        return f"{value:.3f} ({low:.3f}-{high:.3f})"

    def to_markdown(self) -> str:
        """Return the evaluation report rendered as Markdown tables."""
        lines = ["# Guidance evaluation", ""]
        lines.append(f"- Split: {self.split if self.split is not None else 'all'}")
        lines.append(f"- Bootstrap: {self.resamples} resamples, seed {self.seed}")
        if self.run:
            parts = [f"{key}={self.run[key]}" for key in sorted(self.run)]
            lines.append("- Final run: " + ", ".join(parts))
        lines += [
            "",
            "## Summary",
            "",
            "| source | documents | predicted items | gold items | matched "
            "| precision (95% CI) | recall (95% CI) | F1 (95% CI) "
            "| guidance-presence agreement (95% CI) |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for name, result in self.sources.items():
            lines.append(
                "| "
                + " | ".join(
                    [
                        name,
                        str(result.documents),
                        str(result.predicted_items),
                        str(result.gold_items),
                        str(result.matched),
                        self._format_ci(result.precision, result.intervals.get("precision")),
                        self._format_ci(result.recall, result.intervals.get("recall")),
                        self._format_ci(result.f1, result.intervals.get("f1")),
                        self._format_ci(
                            result.guidance_present_accuracy,
                            result.intervals.get("guidance_present_accuracy"),
                        ),
                    ]
                )
                + " |"
            )
        names = list(self.sources)
        lines += ["", "## Per-field exact match over matched pairs", ""]
        lines.append("| field | " + " | ".join(names) + " |")
        lines.append("|---|" + "|".join("---:" for _ in names) + "|")
        for field in _FIELDS:
            values = []
            for name in names:
                result = self.sources[name]
                values.append(f"{result.field_exact.get(field, 0.0):.3f}")
            lines.append(f"| {field} | " + " | ".join(values) + " |")
        lines += ["", "## Error kinds", ""]
        lines.append("| error kind | " + " | ".join(names) + " |")
        lines.append("|---|" + "|".join("---:" for _ in names) + "|")
        for kind in _ERROR_KINDS:
            counts = [str(self.sources[name].confusion.get(kind, 0)) for name in names]
            lines.append(f"| {kind} | " + " | ".join(counts) + " |")
        lines.append("")
        return "\n".join(lines)


def _validate_item(item: Any, *, where: str) -> GoldItem:
    """Validate one A-48 item object and return a :class:`GoldItem`."""
    if not isinstance(item, dict):
        raise ValueError(f"{where}: item must be a JSON object")
    expected = set(_FIELDS)
    actual = set(item)
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    if missing:
        raise ValueError(f"{where}: item is missing field(s) {', '.join(missing)}")
    if extra:
        raise ValueError(f"{where}: item has unexpected field(s) {', '.join(extra)}")

    def _enum(name: str, allowed: Sequence[str]) -> str:
        value = item[name]
        if not isinstance(value, str) or value not in allowed:
            raise ValueError(f"{where}: {name} must be one of {list(allowed)}; got {value!r}")
        return value

    metric = _enum("metric", GUIDANCE_METRICS)
    metric_text = item["metric_text"]
    if not isinstance(metric_text, str) or not metric_text:
        raise ValueError(f"{where}: metric_text must be a non-empty string")
    basis = _enum("basis", GUIDANCE_BASES)
    period_type = _enum("period_type", GUIDANCE_PERIOD_TYPES)
    fiscal_year = item["fiscal_year"]
    if isinstance(fiscal_year, bool) or not isinstance(fiscal_year, int):
        raise ValueError(f"{where}: fiscal_year must be an integer")
    fiscal_quarter = item["fiscal_quarter"]
    if fiscal_quarter is not None:
        if isinstance(fiscal_quarter, bool) or not isinstance(fiscal_quarter, int):
            raise ValueError(f"{where}: fiscal_quarter must be an integer or null")
        if not 1 <= fiscal_quarter <= 4:
            raise ValueError(f"{where}: fiscal_quarter must be 1-4; got {fiscal_quarter}")
    if period_type == "FY" and fiscal_quarter is not None:
        raise ValueError(f"{where}: fiscal_quarter must be null when period_type is FY")
    if period_type == "Q" and fiscal_quarter is None:
        raise ValueError(f"{where}: fiscal_quarter is required when period_type is Q")

    def _bound(name: str) -> float | None:
        value = item[name]
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{where}: {name} must be a number or null")
        number = float(value)
        if not math.isfinite(number):
            raise ValueError(f"{where}: {name} must be finite")
        return number

    low = _bound("low")
    high = _bound("high")
    if low is None and high is None:
        raise ValueError(f"{where}: at least one of low or high must be present")
    if low is not None and high is not None and low > high:
        raise ValueError(f"{where}: low must be <= high")
    qualifier = _enum("qualifier", GUIDANCE_QUALIFIERS)
    unit = _enum("unit", GUIDANCE_UNITS)
    currency = item["currency"]
    if unit == "percent":
        if currency is not None:
            raise ValueError(f"{where}: currency must be null when unit is percent")
    else:
        if currency not in GUIDANCE_CURRENCIES:
            raise ValueError(f"{where}: currency must be one of {GUIDANCE_CURRENCIES}")
        if unit not in (currency, f"{currency}/shares"):
            raise ValueError(f"{where}: unit {unit!r} does not match currency {currency!r}")
    evidence = item["evidence"]
    if not isinstance(evidence, str) or not evidence:
        raise ValueError(f"{where}: evidence must be a non-empty string")
    if len(evidence) > 500:
        raise ValueError(f"{where}: evidence must be at most 500 characters")
    return GoldItem(
        metric=metric,
        metric_text=metric_text,
        basis=basis,
        period_type=period_type,
        fiscal_year=fiscal_year,
        fiscal_quarter=fiscal_quarter,
        low=low,
        high=high,
        qualifier=qualifier,
        unit=unit,
        currency=currency,
        evidence=evidence,
    )


def load_gold(path: Path) -> list[GoldDoc]:
    """Load and validate the reference-set JSONL file at ``path``.

    ``path`` is a JSONL file with one object per reference document carrying
    ``accession``, ``document``, ``cik``, ``ticker``, ``split`` (``dev`` or
    ``test``), ``has_guidance``, ``items`` (each in the A-45 content shape
    without ``source``/``extractor_version``/``item_no``) and ``notes``.
    Returns the documents in file order as :class:`GoldDoc` values with frozen
    :class:`GoldItem` tuples. Raises ``OSError`` when the file cannot be read
    and ``ValueError`` for a malformed line or a field that breaks the A-48
    contract.
    """
    text = Path(path).read_text(encoding="utf-8")
    docs: list[GoldDoc] = []
    seen: set[tuple[str, str]] = set()
    required = {"accession", "document", "cik", "ticker", "split", "has_guidance", "items"}
    allowed = required | {"notes"}
    for lineno, line in enumerate(text.splitlines(), start=1):
        where = f"{path}:{lineno}"
        if not line.strip():
            raise ValueError(f"{where}: blank line is not a JSON object")
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as error:
            raise ValueError(f"{where}: invalid JSON: {error.msg}") from error
        if not isinstance(raw, dict):
            raise ValueError(f"{where}: line must be a JSON object")
        missing = sorted(required - set(raw))
        extra = sorted(set(raw) - allowed)
        if missing:
            raise ValueError(f"{where}: document is missing field(s) {', '.join(missing)}")
        if extra:
            raise ValueError(f"{where}: document has unexpected field(s) {', '.join(extra)}")

        accession = raw["accession"]
        if not isinstance(accession, str) or not _ACCESSION_RE.fullmatch(accession):
            raise ValueError(f"{where}: invalid accession {accession!r}")
        document = raw["document"]
        if not isinstance(document, str) or not document or "/" in document or "\\" in document:
            raise ValueError(f"{where}: invalid document name {document!r}")
        cik = raw["cik"]
        if not isinstance(cik, str) or not _CIK_RE.fullmatch(cik):
            raise ValueError(f"{where}: invalid cik {cik!r}")
        ticker = raw["ticker"]
        if not isinstance(ticker, str) or not ticker:
            raise ValueError(f"{where}: ticker must be a non-empty string")
        split = raw["split"]
        if not isinstance(split, str) or split not in _SPLITS:
            raise ValueError(f"{where}: split must be one of {_SPLITS}; got {split!r}")
        has_guidance = raw["has_guidance"]
        if not isinstance(has_guidance, bool):
            raise ValueError(f"{where}: has_guidance must be a boolean")
        items_raw = raw["items"]
        if not isinstance(items_raw, list):
            raise ValueError(f"{where}: items must be a list")
        notes = raw.get("notes", "")
        if not isinstance(notes, str):
            raise ValueError(f"{where}: notes must be a string")
        items = tuple(
            _validate_item(item, where=f"{where}: item {index}")
            for index, item in enumerate(items_raw, start=1)
        )
        if has_guidance != bool(items):
            raise ValueError(f"{where}: has_guidance must agree with whether items is non-empty")
        key = (accession, document)
        if key in seen:
            raise ValueError(f"{where}: duplicate document {accession}__{document}")
        seen.add(key)
        docs.append(
            GoldDoc(
                accession=accession,
                document=document,
                cik=cik,
                ticker=ticker,
                split=split,
                has_guidance=has_guidance,
                items=items,
                notes=notes,
            )
        )
    return docs


def _key(item: GoldItem) -> tuple[str, str, int, int | None]:
    """Return the matching key ``(metric, period_type, fiscal_year, fiscal_quarter)``."""
    return (item.metric, item.period_type, item.fiscal_year, item.fiscal_quarter)


def _evidence_tokens(evidence: str) -> frozenset[str]:
    """Tokenise evidence into lowercase alphanumeric tokens for overlap scoring."""
    return frozenset(_TOKEN_RE.findall(evidence.lower()))


def _item_sort_key(item: GoldItem) -> tuple[Any, ...]:
    """Return a total, orientation-independent ordering key for an item."""
    return (
        item.metric,
        item.period_type,
        item.fiscal_year,
        -1 if item.fiscal_quarter is None else item.fiscal_quarter,
        item.metric_text,
        item.basis,
        (0, 0.0) if item.low is None else (1, item.low),
        (0, 0.0) if item.high is None else (1, item.high),
        item.qualifier,
        item.unit,
        "" if item.currency is None else item.currency,
        item.evidence,
    )


def _pair_sort_key(pred_item: GoldItem, gold_item: GoldItem) -> tuple[Any, ...]:
    """Return a tie-break key that does not depend on which side is pred or gold."""
    pred_key = _item_sort_key(pred_item)
    gold_key = _item_sort_key(gold_item)
    if pred_key <= gold_key:
        return (pred_key, gold_key)
    return (gold_key, pred_key)


def match_items(
    pred: Sequence[GoldItem], gold: Sequence[GoldItem]
) -> list[tuple[GoldItem | None, GoldItem | None]]:
    """Match predicted items to gold items one-to-one.

    Two items can match only when ``(metric, period_type, fiscal_year,
    fiscal_quarter)`` agree; among compatible pairs the match is greedy by
    descending evidence token overlap with a deterministic tie-break. Returns
    pairs ``(pred_item, gold_item)`` covering every input item exactly once:
    matched pairs and unmatched gold items appear in gold order
    (``(pred_item, gold_item)`` or ``(None, gold_item)``) followed by unmatched
    predictions in prediction order as ``(pred_item, None)``.
    """
    pred_tokens = [_evidence_tokens(item.evidence) for item in pred]
    gold_tokens = [_evidence_tokens(item.evidence) for item in gold]
    edges: list[tuple[int, tuple[Any, ...], int, int]] = []
    for pred_index, pred_item in enumerate(pred):
        pred_key = _key(pred_item)
        for gold_index, gold_item in enumerate(gold):
            if pred_key != _key(gold_item):
                continue
            overlap = len(pred_tokens[pred_index] & gold_tokens[gold_index])
            edges.append((-overlap, _pair_sort_key(pred_item, gold_item), pred_index, gold_index))
    edges.sort(key=lambda edge: (edge[0], edge[1], edge[2], edge[3]))
    pred_match: dict[int, int] = {}
    gold_match: dict[int, int] = {}
    for _, _, pred_index, gold_index in edges:
        if pred_index in pred_match or gold_index in gold_match:
            continue
        pred_match[pred_index] = gold_index
        gold_match[gold_index] = pred_index
    pairs: list[tuple[GoldItem | None, GoldItem | None]] = []
    for gold_index, gold_item in enumerate(gold):
        if gold_index in gold_match:
            pairs.append((pred[gold_match[gold_index]], gold_item))
        else:
            pairs.append((None, gold_item))
    for pred_index, pred_item in enumerate(pred):
        if pred_index not in pred_match:
            pairs.append((pred_item, None))
    return pairs


def _number_close(pred: float, gold: float) -> bool:
    """Return whether ``pred`` is within 0.5 % relative of ``gold`` (exact at zero)."""
    if gold == 0:
        return pred == 0
    return abs(pred - gold) <= _REL_TOL * abs(gold)


def _bound_matches(pred: float | None, gold: float | None) -> bool:
    """Compare one bound: null matches only null, numbers use the 0.5 % tolerance."""
    if gold is None:
        return pred is None
    if pred is None:
        return False
    return _number_close(pred, gold)


def _is_scale_ratio(pred: float, gold: float) -> bool:
    """Return whether ``pred`` differs from ``gold`` by a power of ten scale."""
    if pred == 0 or gold == 0:
        return False
    ratio = abs(pred) / abs(gold)
    if ratio < 1:
        ratio = 1.0 / ratio
    if ratio < 10:
        return False
    exponent = round(math.log10(ratio))
    if exponent < 1:
        return False
    return abs(ratio / (10.0**exponent) - 1.0) <= 0.02


def _bounds_scale_error(pred: GoldItem, gold: GoldItem) -> bool:
    """Return whether either present bound of a pair is off by a decimal scale."""
    for pred_bound, gold_bound in ((pred.low, gold.low), (pred.high, gold.high)):
        if pred_bound is None or gold_bound is None:
            continue
        if _number_close(pred_bound, gold_bound):
            continue
        if _is_scale_ratio(pred_bound, gold_bound):
            return True
    return False


def _percentile(values: Sequence[float], quantile: float) -> float:
    """Return the linearly interpolated ``quantile`` (0-1) of ``values``."""
    ordered = sorted(values)
    if not ordered:
        return 0.0
    position = (len(ordered) - 1) * quantile
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def _bootstrap_intervals(
    records: Sequence[tuple[int, int, int, int]],
    *,
    seed: int,
    resamples: int,
) -> dict[str, tuple[float, float] | None]:
    """Bootstrap 95 % intervals over documents.

    ``records`` holds per-document ``(matched, predicted, gold,
    guidance_present_correct)`` counts. Resamples are drawn with replacement
    using a local ``random.Random(seed)`` so the result is deterministic.
    """
    if resamples <= 0 or not records:
        return {metric: None for metric in _BOOTSTRAP_METRICS}
    rng = random.Random(seed)
    samples: dict[str, list[float]] = {metric: [] for metric in _BOOTSTRAP_METRICS}
    count = len(records)
    for _ in range(resamples):
        matched = 0
        predicted = 0
        gold = 0
        present_correct = 0
        for _ in range(count):
            record = records[rng.randrange(count)]
            matched += record[0]
            predicted += record[1]
            gold += record[2]
            present_correct += record[3]
        precision = matched / predicted if predicted else 0.0
        recall = matched / gold if gold else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        samples["precision"].append(precision)
        samples["recall"].append(recall)
        samples["f1"].append(f1)
        samples["guidance_present_accuracy"].append(present_correct / count)
    return {
        metric: (
            _percentile(values, 0.025),
            _percentile(values, 0.975),
        )
        for metric, values in samples.items()
    }


def _align_unmatched(
    unmatched_pred: Sequence[GoldItem], unmatched_gold: Sequence[GoldItem]
) -> list[tuple[int, int]]:
    """Greedily align unmatched items that look like the same announcement.

    Candidates must share the metric and at least one evidence token; pairs are
    chosen by descending token overlap with a deterministic orientation-free
    tie-break.
    """
    edges: list[tuple[int, tuple[Any, ...], int, int]] = []
    for pred_index, pred_item in enumerate(unmatched_pred):
        pred_tokens = _evidence_tokens(pred_item.evidence)
        for gold_index, gold_item in enumerate(unmatched_gold):
            if pred_item.metric != gold_item.metric:
                continue
            overlap = len(pred_tokens & _evidence_tokens(gold_item.evidence))
            if overlap == 0:
                continue
            edges.append((-overlap, _pair_sort_key(pred_item, gold_item), pred_index, gold_index))
    edges.sort(key=lambda edge: (edge[0], edge[1], edge[2], edge[3]))
    used_pred: set[int] = set()
    used_gold: set[int] = set()
    aligned: list[tuple[int, int]] = []
    for _, _, pred_index, gold_index in edges:
        if pred_index in used_pred or gold_index in used_gold:
            continue
        used_pred.add(pred_index)
        used_gold.add(gold_index)
        aligned.append((pred_index, gold_index))
    return aligned


def _classify_aligned(pred_item: GoldItem, gold_item: GoldItem) -> str | None:
    """Classify an evidence-aligned unmatched pair, or return ``None``."""
    if _key(pred_item) != _key(gold_item):
        return "wrong_period"
    if pred_item.basis != gold_item.basis:
        return "wrong_basis"
    if _bounds_scale_error(pred_item, gold_item):
        return "wrong_scale"
    return None


def _field_matches(field: str, pred_item: GoldItem, gold_item: GoldItem) -> bool:
    """Return whether ``pred_item`` matches ``gold_item`` on ``field``."""
    if field == "low":
        return _bound_matches(pred_item.low, gold_item.low)
    if field == "high":
        return _bound_matches(pred_item.high, gold_item.high)
    return bool(getattr(pred_item, field) == getattr(gold_item, field))


def score(
    pred_by_doc: Mapping[tuple[str, str], Sequence[GoldItem]],
    gold_docs: Sequence[GoldDoc],
    *,
    seed: int = 0,
    resamples: int = 1000,
) -> EvalReport:
    """Score predicted items against reference documents.

    ``pred_by_doc`` maps a document key ``(accession, document)`` to its
    predicted items (a missing key means no predicted items); ``gold_docs`` is
    the reference documents to score over. ``seed`` seeds the bootstrap and
    ``resamples`` is the number of bootstrap resamples over documents (default
    1,000). Returns an :class:`EvalReport` with item precision, recall and F1,
    exact-match rates per field over matched pairs (``low``/``high`` within
    0.5 % relative, null matching only null, other fields exact),
    document-level guidance-presence agreement, bootstrap 95 % intervals and
    the most common error kinds. Raises ``ValueError`` for a negative
    ``resamples``.
    """
    if resamples < 0:
        raise ValueError(f"resamples must be zero or positive; got {resamples}")

    predicted_total = 0
    gold_total = 0
    matched_total = 0
    field_correct = {field: 0 for field in _FIELDS}
    guidance_correct = 0
    confusion = {kind: 0 for kind in _ERROR_KINDS}
    records: list[tuple[int, int, int, int]] = []

    for doc in gold_docs:
        key = (doc.accession, doc.document)
        pred_items = list(pred_by_doc.get(key, ()))
        gold_items = list(doc.items)
        pairs = match_items(pred_items, gold_items)
        matched_pairs: list[tuple[GoldItem, GoldItem]] = []
        unmatched_pred: list[GoldItem] = []
        unmatched_gold: list[GoldItem] = []
        for pred_item, gold_item in pairs:
            if pred_item is not None and gold_item is not None:
                matched_pairs.append((pred_item, gold_item))
            elif pred_item is not None:
                unmatched_pred.append(pred_item)
            elif gold_item is not None:
                unmatched_gold.append(gold_item)

        matched_here = len(matched_pairs)
        predicted_total += len(pred_items)
        gold_total += len(gold_items)
        matched_total += matched_here
        for pred_item, gold_item in matched_pairs:
            for field in _FIELDS:
                if _field_matches(field, pred_item, gold_item):
                    field_correct[field] += 1
            if pred_item.basis != gold_item.basis:
                confusion["wrong_basis"] += 1
            if _bounds_scale_error(pred_item, gold_item):
                confusion["wrong_scale"] += 1

        consumed_pred: set[int] = set()
        consumed_gold: set[int] = set()
        for pred_index, gold_index in _align_unmatched(unmatched_pred, unmatched_gold):
            kind = _classify_aligned(unmatched_pred[pred_index], unmatched_gold[gold_index])
            if kind is None:
                continue
            confusion[kind] += 1
            consumed_pred.add(pred_index)
            consumed_gold.add(gold_index)
        confusion["spurious_item"] += len(unmatched_pred) - len(consumed_pred)
        confusion["missed_item"] += len(unmatched_gold) - len(consumed_gold)

        present_correct = int((len(pred_items) > 0) == doc.has_guidance)
        guidance_correct += present_correct
        records.append((matched_here, len(pred_items), len(gold_items), present_correct))

    precision = matched_total / predicted_total if predicted_total else 0.0
    recall = matched_total / gold_total if gold_total else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    field_exact = {
        field: (field_correct[field] / matched_total if matched_total else 0.0) for field in _FIELDS
    }
    document_count = len(gold_docs)
    guidance_accuracy = guidance_correct / document_count if document_count else 0.0
    intervals = _bootstrap_intervals(records, seed=seed, resamples=resamples)
    ordered_confusion = dict(sorted(confusion.items(), key=lambda pair: (-pair[1], pair[0])))
    result = SourceMetrics(
        source="pred",
        documents=document_count,
        predicted_items=predicted_total,
        gold_items=gold_total,
        matched=matched_total,
        precision=precision,
        recall=recall,
        f1=f1,
        field_exact=field_exact,
        field_correct=field_correct,
        guidance_present_correct=guidance_correct,
        guidance_present_accuracy=guidance_accuracy,
        intervals=intervals,
        confusion=ordered_confusion,
    )
    return EvalReport(
        {result.source: result},
        seed=seed,
        resamples=resamples,
    )
