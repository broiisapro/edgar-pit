"""Interactive gold-set labelling tool (decision A-48).

``run_labeller`` is the body of ``edgarpit label``: it walks the documents of a
sample CSV that have not yet been labelled, shows the highlighted candidate
sentences and text, records each document's items in the A-45 content shape
immediately and atomically, and resumes from whatever the gold JSONL already
holds. ``check_gold`` is the ``edgarpit label --check`` validation pass.
"""

from __future__ import annotations

from pathlib import Path


def run_labeller(sample: Path, gold: Path, *, docs_dir: Path) -> None:
    """Label the unlabelled documents of ``sample`` into ``gold``.

    ``sample`` is the sample CSV (at least ``accession``, ``document``, ``cik``,
    ``ticker`` and ``split`` columns), ``gold`` the output gold JSONL file and
    ``docs_dir`` the directory holding one cleaned text file per document named
    ``<accession>__<document>.txt``. Documents already present in ``gold`` are
    skipped, so an interrupted session resumes where it stopped; each confirmed
    document is appended atomically (temporary file plus rename) as a
    :class:`~edgarpit.guidance.evaluate.GoldDoc`-shaped JSON object. Returns
    ``None``. Raises ``NotImplementedError`` until implemented.
    """
    raise NotImplementedError("run_labeller is not implemented yet")


def check_gold(gold: Path) -> None:
    """Validate a gold JSONL file and print its document and item counts.

    ``gold`` is a gold JSONL file in the A-48 shape (see
    :func:`edgarpit.guidance.evaluate.load_gold`). Prints the validation counts
    and exits non-zero with the problems when the file is invalid. Returns
    ``None`` when the file is valid. Raises ``NotImplementedError`` until
    implemented.
    """
    raise NotImplementedError("check_gold is not implemented yet")
