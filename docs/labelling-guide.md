# Labelling guide — guidance gold set (decision A-48)

This guide explains how to label the press releases in
`tests/fixtures/guidance/sample.csv` with `edgarpit label` and what counts as a
forward-guidance item. The labels are a reference set produced by an LLM
annotator (a different model from the extractor under evaluation) and not
reviewed by a person; every score is agreement with those reference labels,
never accuracy against human judgement, and consistency matters more than
speed.

## Running the labeller

```bash
uv run edgarpit label \
  --sample tests/fixtures/guidance/sample.csv \
  --gold labels/gold.jsonl \
  --docs tests/fixtures/guidance/docs
```

`labels/` is git-ignored. The labeller resumes at the first document not yet in
`labels/gold.jsonl`, so quitting and starting again never repeats finished work.
Each confirmed document is written immediately to the gold JSONL through an
atomic temp-file rename, so a crash cannot lose a document you confirmed.

For each document you see:

- the **header**: ticker, document date, split (`dev` or `test`), how many
  documents of each split are done out of the total, and the time per document
  (last and average);
- **candidate sentences**: sentences that contain a guidance keyword (such as
  `expects`, `guidance`, `outlook`, `forecast`, `range`, `approximately`,
  `at least`) and at least one number, numbered in document order;
- the **cleaned text** in a pager (`q` exits the pager, not the labeller), with
  line numbers and candidate sentences highlighted.

Keys at the document prompt:

| Key | Action |
|---|---|
| `a` | add an item: choose evidence by candidate number (`1`, `c1`) or line range (`12-14`, `l12`), review the defaults inferred from that sentence, press Enter to accept or `e` to edit any field |
| `e` | edit an existing item (every field is prefilled; Enter keeps the value) |
| `d` | delete an existing item |
| `f` or Enter | finish and save the document with its items |
| `n` | save the document as having no guidance (asks before discarding items) |
| `s` | skip for now; the document comes back later in the session |
| `b` | go back to the previous document (its items can be edited; confirmed documents stay saved) |
| `q` | quit; confirmed documents are already saved |
| `h` | show the key help |

## What counts as guidance

An item must be **all three**:

1. **Forward-looking** — about a future period or a future result (a fiscal
   year or quarter that has not been reported yet, or a raised/lowered/reaffirmed
   outlook for one). Reported results for a finished period are not guidance.
2. **Company-issued** — the company's own expectation, forecast, target,
   outlook or guidance, not a third party's opinion or a consensus.
3. **Numeric** — a quantified amount, range or percentage (or a point estimate,
   an open-ended bound, or an approximate figure). Pure qualitative statements
   such as "we expect strong growth" are not items.

A document can contain several items, in different periods or for different
metrics. If the company raises, lowers or reaffirms guidance, record the
**current** figure stated in the release (not the old figure it is raised from
or lowered from unless the sentence states only a change).

## What does not count

- **Reported results.** "Revenue rose 8% to $1.2 billion in the fourth quarter"
  describes a completed period, not guidance. Comparisons with last year and
  margins on reported results are results too.
- **Third-party expectations.** "Analysts expect revenue of $1.1 billion" or
  consensus figures are not company-issued guidance.
- **Long-term aspirations without a period.** "We aim to be the leading
  provider in our category" has no forward period and no number. A multi-year
  numeric ambition is only an item when it names a measurable period the
  dataset can represent (a fiscal year `FY` or quarter `Q`; half-year or
  open-ended "someday" targets are not in the A-45 shape).
- **Ranges for unrelated items.** A range of product shipments, store counts,
  share repurchases, hedging volumes or timing ("between 3 and 5 million units
  shipped in the quarter") is not forward guidance about a financial metric.
  Only the A-45 metrics (revenue, EPS, margins, operating income, net income,
  EBITDA, capex, free cash flow, or another clearly labelled financial measure)
  belong in an item.
- **Backward-looking comparisons and accounting notes.** Tax rate guidance with
  no period, historical restatement notes and definitions of non-GAAP
  reconciliations are not guidance unless they state a forward figure for a
  future period.

## How to record each field

- **metric_text** — the document's own label, verbatim (for example
  `net sales`, `adjusted EPS`, `gross margin`).
- **metric** — the A-45 canonical metric chosen from the menu:
  `revenue`, `eps_diluted`, `eps_adjusted`, `gross_margin`, `operating_margin`,
  `operating_income`, `net_income`, `ebitda_adjusted`, `capex`,
  `free_cash_flow`, `other`.
- **basis** — `gaap`, `non_gaap` or `unspecified`: use `non_gaap` for adjusted,
  non-GAAP or EBITDA-like figures, `gaap` for reported-basis figures, and
  `unspecified` when the sentence does not say.
- **period** — `period_type` is `FY` (then `fiscal_quarter` is null) or `Q`
  (then `fiscal_quarter` is 1–4). `fiscal_year` is the calendar year in which
  the issuer's fiscal year ends (an October-ending fiscal 2026 ends in October
  2026 and is `fiscal_year=2026`; Apple's year ending September 2026 is fiscal
  2026). Use the issuer's fiscal calendar, not the calendar year in which the
  press release was published.
- **low and high** — whole units, never thousands or millions: `$1.2 billion`
  is `1200000000`. Percentages are percent points: `42.5%` is `42.5`, not
  `0.425`.
- **qualifier** — `point`, `range`, `approximately`, `at_least` or `at_most`,
  following the wording below.
- **unit** — `USD`, `CAD`, `USD/shares`, `CAD/shares` or `percent`. The
  currency is implied by the unit: `percent` has no currency; `USD/shares` is
  USD per share; `CAD` is Canadian dollars.
- **evidence** — the verbatim sentence from the cleaned text that states the
  figure, 1–500 characters, chosen by candidate number or line range. Do not
  paraphrase or edit it; `--check` rejects evidence that is not a substring of
  the document.

### Ranges

A range with a lower and upper bound is `qualifier=range`, with `low` the lower
bound and `high` the upper bound. "Between X and Y", "from X to Y" and "X to Y"
are ranges. If the wording is approximate over a range ("approximately $1.2
billion to $1.4 billion"), record the bounds as a range and keep the wording in
the evidence; use `approximately` for a single approximate figure.

### Approximately

A single approximate figure ("approximately $150 million", "about 42%", "roughly
$2.10 per share") is `qualifier=approximately` with `low` equal to `high` and
the stated number in both. Do not convert it to a range.

### Per-share amounts

EPS and per-share guidance use unit `USD/shares` or `CAD/shares`; `low` and
`high` are the per-share amounts (for example `2.10`, not millions). An
adjusted or non-GAAP EPS label is `metric=eps_adjusted`, `basis=non_gaap`; a
GAAP or diluted EPS label is `metric=eps_diluted`, `basis=gaap`.

### Margins

Gross and operating margins use unit `percent` (currency blank) with percent
points: a 42.5% gross margin is `unit=percent`, `low=42.5`, `high=42.5` for a
point or `low=40`, `high=42.5` for a range. `gross margin`, `gross profit
margin`, `operating margin` and `operating profit margin` map to
`gross_margin` and `operating_margin`.

### Open ends: at least and at most

- "at least $500 million", "more than $500 million", "no less than $500
  million": `qualifier=at_least`, `low=500000000`, `high` blank.
- "at most $80 million", "up to $80 million", "less than $80 million":
  `qualifier=at_most`, `low` blank, `high=80000000`.

Do not invent the missing bound.

### Raised, lowered and reaffirmed guidance

Record the **current** figures the company states today, once, with the
sentence that contains them. Do not add a second item for the old figure it is
being compared with, and do not average the two. For example, "the company
raised its fiscal 2027 revenue guidance to $2.4 billion to $2.5 billion" is one
`revenue` item for FY 2027 with `low=2400000000`, `high=2500000000`,
`qualifier=range`. A reaffirmed range is recorded the same way as the original
range because it is still the current company outlook.

### Multiple periods and multiple metrics

Create one item per `(metric, period)` pair. If one sentence gives two periods
("fiscal 2026 revenue of ... and first-quarter fiscal 2027 revenue of ..."),
record two items with the same evidence sentence and the appropriate period in
each. If a document gives a full-year range and a next-quarter range for the
same metric, that is two items.

## Ten short examples

These examples are illustrative sentences written from scratch for this guide;
the companies are invented. In the labeller, choose the evidence sentence or
line range first and the defaults are prefilled from the normaliser, then edit
any field that differs from the expected row.

1. **Full-year revenue range, USD**
   - Sentence: "Northwind Components expects fiscal 2027 revenue of $1.20 billion to $1.40 billion."
   - Record: `metric=revenue`, `metric_text="revenue"`, `basis=gaap`, `FY 2027`, `low=1200000000`, `high=1400000000`, `qualifier=range`, `unit=USD`.

2. **Quarterly adjusted EPS point estimate**
   - Sentence: "Lumen Bio anticipates fourth-quarter fiscal 2026 adjusted EPS of $2.10."
   - Record: `metric=eps_adjusted`, `metric_text="adjusted EPS"`, `basis=non_gaap`, `Q 2026 Q4`, `low=2.1`, `high=2.1`, `qualifier=point`, `unit=USD/shares`.

3. **Approximate gross margin**
   - Sentence: "Cedar Foods expects gross margin of approximately 42.5% for fiscal 2027."
   - Record: `metric=gross_margin`, `metric_text="gross margin"`, `basis=gaap`, `FY 2027`, `low=42.5`, `high=42.5`, `qualifier=approximately`, `unit=percent`.

4. **At-least capital expenditures in CAD**
   - Sentence: "Atlas Grid plans capital expenditures of at least C$500 million in fiscal 2026."
   - Record: `metric=capex`, `metric_text="capital expenditures"`, `basis=gaap`, `FY 2026`, `low=500000000`, `high` blank, `qualifier=at_least`, `unit=CAD`.

5. **At-most operating income**
   - Sentence: "Harbor Tools expects operating income of up to $80 million in fiscal 2027."
   - Record: `metric=operating_income`, `metric_text="operating income"`, `basis=gaap`, `FY 2027`, `low` blank, `high=80000000`, `qualifier=at_most`, `unit=USD`.

6. **Operating margin range**
   - Sentence: "Solstice Materials expects operating margin between 18% and 20% for fiscal 2027."
   - Record: `metric=operating_margin`, `metric_text="operating margin"`, `basis=gaap`, `FY 2027`, `low=18`, `high=20`, `qualifier=range`, `unit=percent`.

7. **Approximate free cash flow**
   - Sentence: "Riverport Logistics expects free cash flow of approximately $150 million in fiscal 2026."
   - Record: `metric=free_cash_flow`, `metric_text="free cash flow"`, `basis=non_gaap`, `FY 2026`, `low=150000000`, `high=150000000`, `qualifier=approximately`, `unit=USD`.

8. **Raised revenue guidance: record the current range**
   - Sentence: "After a stronger quarter, Meridian Cloud raises its fiscal 2027 revenue guidance to $2.4 billion to $2.5 billion."
   - Record: one item, `metric=revenue`, `metric_text="revenue"`, `basis=gaap`, `FY 2027`, `low=2400000000`, `high=2500000000`, `qualifier=range`, `unit=USD`; do not add the old range.

9. **Lowered per-share guidance in CAD**
   - Sentence: "Maple Devices lowers fiscal 2027 adjusted EPS guidance to C$3.10 to C$3.30."
   - Record: `metric=eps_adjusted`, `metric_text="adjusted EPS"`, `basis=non_gaap`, `FY 2027`, `low=3.1`, `high=3.3`, `qualifier=range`, `unit=CAD/shares`.

10. **Two periods in one document**
    - Sentences: "Lakeview Retail expects fiscal 2026 revenue of $980 million to $1.00 billion. It also expects first-quarter fiscal 2027 revenue of $240 million to $255 million."
    - Record: two `revenue` items. First: `FY 2026`, `low=980000000`, `high=1000000000`, `qualifier=range`, `unit=USD`, evidence the first sentence. Second: `Q 2027 Q1`, `low=240000000`, `high=255000000`, `qualifier=range`, `unit=USD`, evidence the second sentence.

## Checking your labels

```bash
uv run edgarpit label --check --gold labels/gold.jsonl
```

`--check` validates the JSONL schema, the `has_guidance`/`items` consistency,
period and unit consistency, duplicate documents and every evidence substring
against the cleaned texts in `tests/fixtures/guidance/docs`, then prints counts
by split, guidance presence, qualifier and metric. It exits 1 and lists every
problem when anything is wrong, without modifying the file.
