# Guidance evaluation reference set (decision U-3)

`gold.jsonl` in this directory is the **reference set** for the forward-guidance
evaluation, built from `sample.csv` (160 press releases, seed 20261221) and the
cleaned document texts under `docs/`.

## Provenance

The labels are a **reference set produced by an LLM annotator (a different
model from the extractor under evaluation) and not reviewed by a person**. They
are not human-labelled ground truth; the deviation from the "hand-labeled"
wording of FR-3.2 is recorded in the Epic 09 evaluation document and the
release notes.

Every score against this set measures **agreement with the reference labels**,
not accuracy against human judgement. Agreement between two models can share
the same blind spots.

## What is stored

- `sample.csv`: the 160-press-release sample manifest (identifiers, split,
  fiscal year-end month, document date).
- `docs/<accession>__<document>.txt`: the cleaned text of each sampled
  document, exactly as stored in `main.filings_text`.
- `gold.jsonl`: one JSON object per document, in sample order, with canonical
  key order. Labels themselves (items and `has_guidance`) are unchanged from
  the annotator's output. Each `notes` value begins with
  `reference label: LLM annotator, not human-reviewed`; where the annotator
  left a review comment, it is kept as
  `annotator note: <text>` after that provenance statement.

The file passes `uv run edgarpit label --check --gold tests/fixtures/guidance/gold.jsonl`
and `edgarpit.guidance.evaluate.load_gold`.
