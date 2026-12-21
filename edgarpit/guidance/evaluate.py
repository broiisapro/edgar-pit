"""Gold-set loading, item matching and evaluation metrics (decisions A-48, A-49).

A :class:`GoldItem` is one human-labelled guidance item in the A-45 content
shape (without the extractor bookkeeping columns), and a :class:`GoldDoc` is
one labelled press release: its identifiers (accession, document, CIK, ticker,
dev/test split), whether it contains guidance, its items and notes. Matching is
one-to-one on ``(metric, period_type, fiscal_year, fiscal_quarter)``, greedy by
evidence overlap; ``score`` reports per-source precision, recall and F1,
per-field exact-match rates over matched pairs, document-level guidance-presence
accuracy and bootstrap 95 % intervals over documents.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class GoldItem:
    """One labelled guidance item from ``gold.jsonl``.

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
    """One labelled press release from ``gold.jsonl``.

    ``accession``, ``document``, ``cik``, ``ticker`` and ``split`` (``dev`` or
    ``test``) identify the document; ``has_guidance`` states whether the human
    found any guidance in it, ``items`` holds its labelled items in document
    order and ``notes`` any free-text remark (empty when none).
    """

    accession: str
    document: str
    cik: str
    ticker: str
    split: str
    has_guidance: bool
    items: tuple[GoldItem, ...]
    notes: str = ""


class EvalReport:
    """Result of :func:`score`: metrics, intervals and error summaries.

    ``to_json`` returns the report as JSON text and ``to_markdown`` returns the
    human-readable tables; both are deterministic for the same report.
    """

    def to_json(self) -> str:
        """Return the evaluation report serialised as JSON text.

        Raises ``NotImplementedError`` until implemented.
        """
        raise NotImplementedError("EvalReport.to_json is not implemented yet")

    def to_markdown(self) -> str:
        """Return the evaluation report rendered as Markdown tables.

        Raises ``NotImplementedError`` until implemented.
        """
        raise NotImplementedError("EvalReport.to_markdown is not implemented yet")


def load_gold(path: Path) -> list[GoldDoc]:
    """Load and validate the gold JSONL file at ``path``.

    ``path`` is a JSONL file with one object per labelled document carrying
    ``accession``, ``document``, ``cik``, ``ticker``, ``split`` (``dev`` or
    ``test``), ``has_guidance``, ``items`` (each in the A-45 content shape
    without ``source``/``extractor_version``/``item_no``) and ``notes``.
    Returns the documents in file order as :class:`GoldDoc` values with frozen
    :class:`GoldItem` tuples. Raises ``OSError`` when the file cannot be read
    and ``ValueError`` for a malformed line or a field that breaks the A-48
    contract. Raises ``NotImplementedError`` until implemented.
    """
    raise NotImplementedError("load_gold is not implemented yet")


def match_items(
    pred: Sequence[GoldItem], gold: Sequence[GoldItem]
) -> list[tuple[GoldItem | None, GoldItem | None]]:
    """Match predicted items to gold items one-to-one.

    Two items can match only when ``(metric, period_type, fiscal_year,
    fiscal_quarter)`` agree; among compatible pairs the match is greedy by
    descending evidence token overlap with a deterministic tie-break. Returns
    pairs ``(pred_item, gold_item)`` covering every input item exactly once:
    unmatched predictions appear as ``(pred_item, None)`` and unmatched gold
    items as ``(None, gold_item)``. Raises ``NotImplementedError`` until
    implemented.
    """
    raise NotImplementedError("match_items is not implemented yet")


def score(
    pred_by_doc: Mapping[tuple[str, str], Sequence[GoldItem]],
    gold_docs: Sequence[GoldDoc],
    *,
    seed: int = 0,
    resamples: int = 1000,
) -> EvalReport:
    """Score predicted items against gold documents.

    ``pred_by_doc`` maps a document key ``(accession, document)`` to its
    predicted items (a missing key means no predicted items); ``gold_docs`` is
    the gold documents to score over. ``seed`` seeds the bootstrap and
    ``resamples`` is the number of bootstrap resamples over documents (default
    1,000). Returns an :class:`EvalReport` with item precision, recall and F1,
    exact-match rates per field over matched pairs (``low``/``high`` within
    0.5 % relative, null matching only null, other fields exact),
    document-level guidance-present accuracy, bootstrap 95 % intervals and the
    most common error kinds. Raises ``ValueError`` for a negative ``resamples``
    and ``NotImplementedError`` until implemented.
    """
    raise NotImplementedError("score is not implemented yet")
