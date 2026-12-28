# Epic 09 — Guidance evaluation

The labels used in this evaluation are a **reference set produced by an LLM annotator (a different model from the extractor under evaluation) and not reviewed by a person**. Every score below is **agreement with those reference labels**, never accuracy against human judgement: agreement between two models can share the same blind spots. This is a deviation from PRD FR-3.2's "hand-labeled" requirement (decision U-3), recorded here and in the v2.0.0 release notes.

## Goal

Epic 08 adds forward-guidance extraction: an LLM extractor and a deterministic regex baseline turn Item 2.02 press releases into the A-45 `raw.guidance` record. This epic adds the fixed reference set and the evaluation harness that measures both extractors against it (FR-3.2, decisions A-48/A-49), and produces the one final evaluation on the held-out `test` split (issue #181).

The epic ends when:

- 160 press releases are sampled deterministically (seed `20261221`), split by issuer into `dev` and `test`, cleansed-text copies committed, and labelled into `gold.jsonl` (decision A-48; issues #146, #150);
- `edgarpit/guidance/evaluate.py` validates the reference set, matches predicted items one-to-one, computes per-source item precision/recall/F1, per-field exact-match rates, document-level guidance-presence agreement and bootstrap 95 % intervals (decision A-49; issue #152);
- `edgarpit eval-guidance --source both --split test --final --recorded tests/fixtures/guidance/raw --out reports/` replays the committed recordings without a key and writes `reports/guidance-eval.json` and `reports/guidance-eval.md`;
- a test re-runs the evaluation from the committed recordings and fails if the committed JSON or Markdown drifts from the code and recordings.

Everything below describes the merged code at the commit that added this document. The final test numbers were produced once on the `prompt-v4` and `regex-v4` extractors.

## Gold set

### Sample design (decision A-48; issue #146)

The sample is a pure function of the live build database and seed `20261221`, produced by `tools/build_guidance_sample.py`:

- **Eligibility:** an `EX-99.1` exhibit in `main.filings_text` whose filing carries 8-K Item 2.02 in `main.events_8k`, whose authoritative `raw.filings.acceptance_ts` is at or after `2014-06-01T00:00:00Z`, and whose issuer has a ticker and country in `raw.universe`.
- **Size:** 160 documents, at most 2 per issuer, stratified across acceptance years in proportion to each year's eligible count (largest-remainder allocation, ties to the earlier year); every Canadian issuer with an eligible release is included first, then ordinary candidates fill the remaining slots. Ordinary documents are capped at 35,000 UTF-8 bytes (45,000 for the Canadian reservations) and the committed texts stay under 4 MB.
- **Ordering:** by `acceptance_ts`, accession and document. The committed sample covers 110 issuers, 121 US and 39 Canadian documents, accepted between 2014-07-24 and 2026-10-29.
- **Split by issuer:** issuers are ordered by `sha256("<seed>:split:<cik>")` and the first `max(1, min(n - 1, (3n + 5) // 10))` issuers (33 of 110) are `dev`; the rest are `test`. No issuer appears in both splits: `dev` has 48 documents from 33 issuers; `test` has 112 documents from 77 issuers.

| split | documents | issuers | US / CA documents | acceptance years | with guidance | without guidance | reference items |
|---|---:|---:|---:|---|---:|---:|---:|
| dev | 48 | 33 | 37 / 11 | 2014–2026 (2–5 per year) | 34 | 14 | 178 |
| test | 112 | 77 | 84 / 28 | 2014–2026 (4–11 per year) | 65 | 47 | 367 |
| all | 160 | 110 | 121 / 39 | 2014–2026 (6–14 per year) | 99 | 61 | 545 |

The reference items on the test split are 202 FY and 165 Q periods; 143 `gaap`, 137 `non_gaap` and 87 `unspecified`; 234 `range`, 77 `approximately`, 46 `point`, 8 `at_least` and 2 `at_most`; units 194 `USD`, 104 `percent`, 68 `USD/shares` and 1 `CAD`. `other` is the most common metric (131 of 367), then `revenue` (65), `eps_adjusted` (38), `eps_diluted` (34) and `net_income` (26). The largest single document is HWM 2020 Q1 with 27 items.

### Provenance (decision U-3)

The 160 labels in `tests/fixtures/guidance/gold.jsonl` were produced by an LLM annotator and **not reviewed by a person**. The repository states that plainly and without vendor or model names: the set is the **reference set**, every `notes` value starts `reference label: LLM annotator, not human-reviewed`, and 92 documents also carry an `annotator note:` recording an ambiguity or rule applied. PRD FR-3.2 asks for "hand-labeled" labels; that requirement is **not met** and the deviation is recorded here and in the v2.0.0 release notes (decision U-3).

Agreement between the extractor and this reference set is therefore **not** a measure of accuracy against human judgement, and a high score does not rule out shared blind spots between the annotator and the extractor under evaluation.

### Labelling guide

The labelling rules are in [`docs/labelling-guide.md`](labelling-guide.md). An item must be all three of:

1. **Forward-looking** — about a future period or a raised/lowered/reaffirmed outlook for one, not a reported result.
2. **Company-issued** — the company's own expectation, forecast, target or guidance, not a third-party consensus.
3. **Numeric** — a quantified amount, range, percentage, point estimate, open-ended bound or approximate figure for an A-45 metric.

The guide also fixes field conventions: `metric_text` is the document's own label verbatim; `metric` and `basis` use the A-45 enums; a fiscal year is numbered by the calendar year in which it ends; amounts are whole units and percentages are percent points; ranges use `range`, single approximate values use `approximately`, and open ends use `at_least`/`at_most` without inventing the missing bound; raised/lowered guidance records the current figure once; one item is recorded per `(metric, period)`; `evidence` is a 1–500 character verbatim substring of the cleaned text. Reported results, third-party expectations, qualitative statements, non-financial ranges, runway/run-rate targets and cost-saving changes are excluded. `uv run edgarpit label --check --gold tests/fixtures/guidance/gold.jsonl` validates all 160 documents and 545 items and exits 0.

## Matching rules and metrics (decision A-49; issue #152)

The harness is `edgarpit/guidance/evaluate.py` with the CLI body in `edgarpit/guidance/cli_eval.py` and tests in `tests/test_guidance_eval.py`.

- **Item key and matching.** A predicted item can match a reference item only when `(metric, period_type, fiscal_year, fiscal_quarter)` agree; **matching ignores `basis`**, so a GAAP/non-GAAP mismatch does not stop a match. Among compatible pairs, matching is one-to-one and greedy by descending evidence token overlap, with a deterministic, orientation-free tie-break. Unmatched predictions are spurious; unmatched reference items are missed.
- **Item scores.** Per source: precision = matched / predicted, recall = matched / reference, F1 = harmonic mean (0 when a denominator is zero).
- **Per-field exact match.** Over matched pairs only: `low` and `high` match when both are null or within 0.5 % relative of the reference value (exact at zero; a number never matches null); every other field (`metric`, `metric_text`, `basis`, `period_type`, `fiscal_year`, `fiscal_quarter`, `qualifier`, `unit`, `currency`, `evidence`) must match exactly.
- **Document-level guidance-presence agreement.** Whether a document has at least one predicted item is compared with `has_guidance`; the metric is the fraction of documents that agree. The JSON key `guidance_present_accuracy` keeps its older name for compatibility, while the report and its Markdown column call the score guidance-presence agreement.
- **Intervals.** Bootstrap 95 % intervals over documents: 1,000 resamples drawn with replacement using seed 0, percentile endpoints (2.5 % / 97.5 %) for precision, recall, F1 and guidance-presence agreement.
- **Error kinds.** Missing and extra items are classified: unmatched prediction/reference pairs that share a metric and evidence tokens are aligned and labelled `wrong_period`, `wrong_basis` or `wrong_scale` (a bound off by a power of ten); the rest are `spurious_item` / `missed_item`. Matched pairs can additionally be counted as `wrong_basis` or `wrong_scale` while still contributing to item precision and recall, so the error-kind counts overlap and are diagnostics, not a partition of all errors.
- **Split discipline.** Prompt and pattern tuning use `dev` only; `edgarpit eval-guidance --split test` exits 2 without `--final`, and `--final` records the prompt version, regex version, UTC timestamp and git SHA in the report.

The evaluation replays LLM responses from `tests/fixtures/guidance/raw/` through the provider's `recorded` mode and never calls a live endpoint, so it needs no key and makes no network request. The regex source runs `regex_extract` directly over the same cleaned texts.

## Results

### Final test split

All scores below are agreement with the reference set produced by an LLM annotator and not reviewed by a person; they are not accuracy against human judgement (decision U-3).

**Table — agreement with the reference labels on the test split (112 documents, 367 reference items, 1,000-resample 95 % bootstrap intervals in parentheses):**

| source | version | predicted items | matched | precision (95 % CI) | recall (95 % CI) | F1 (95 % CI) | guidance-presence agreement (95 % CI) |
|---|---|---:|---:|---:|---:|---:|---:|
| LLM (`prompt-v4`) | prompt-v4 | 387 | 321 | 0.829 (0.764–0.896) | 0.875 (0.814–0.934) | 0.851 (0.798–0.900) | 0.973 (0.938–1.000) |
| regex (`regex-v4`) | regex-v4 | 262 | 129 | 0.492 (0.389–0.605) | 0.351 (0.269–0.440) | 0.410 (0.333–0.484) | 0.821 (0.750–0.893) |

Unrounded: LLM precision 0.829457, recall 0.874659, F1 0.851459, guidance-presence agreement 0.973214; regex precision 0.492366, recall 0.351499, F1 0.410191, guidance-presence agreement 0.821429. Unmatched totals are 66 spurious / 46 missed for the LLM and 133 spurious / 238 missed for regex; the error-kind table splits off the aligned wrong-period pairs.

**Two cautions next to the headline F1.** Item matching ignores `basis`, so the F1 above counts items as matched even when the accounting basis differs; the LLM's `basis` agrees on only 0.735 of matched items (85 wrong-basis cases), so GAAP/non-GAAP labels need care. Agreement also fell from dev to test — LLM F1 0.940 to 0.851 and regex 0.632 to 0.410 — so the dev numbers were optimistic from tuning.

**Per-field exact match over matched pairs (LLM 321 matched pairs, regex 129 matched pairs):**

| field | LLM | regex |
|---|---:|---:|
| metric | 1.000 | 1.000 |
| metric_text | 0.670 | 0.566 |
| basis | 0.735 | 0.791 |
| period_type | 1.000 | 1.000 |
| fiscal_year | 1.000 | 1.000 |
| fiscal_quarter | 1.000 | 1.000 |
| low | 0.919 | 0.643 |
| high | 0.922 | 0.674 |
| qualifier | 0.981 | 0.791 |
| unit | 0.981 | 0.938 |
| currency | 0.981 | 0.938 |
| evidence | 0.555 | 0.419 |

**Error kinds (diagnostic counts; aligned wrong-period pairs replace one missed and one spurious count, and matched pairs can also count as wrong basis or wrong scale):**

| error kind | LLM | regex |
|---|---:|---:|
| missed_item | 39 | 212 |
| spurious_item | 59 | 107 |
| wrong_period | 7 | 26 |
| wrong_scale | 0 | 4 |
| wrong_basis | 85 | 27 |

### Dev split — tuning numbers, not held-out results

These numbers were produced while tuning and must not be read as held-out evidence. `prompt-v4` and `regex-v4` were selected on `dev`; the `test` split was scored once, after both versions were fixed. Agreement fell from dev to test — LLM F1 0.940 to 0.851 and regex 0.632 to 0.410 — so the dev numbers were optimistic from tuning.

**Table — dev tuning numbers (48 documents, 178 reference items; agreement with the reference labels, not accuracy):**

| source | version | predicted items | matched | precision (95 % CI) | recall (95 % CI) | F1 (95 % CI) | guidance-presence agreement (95 % CI) |
|---|---|---:|---:|---:|---:|---:|---:|
| LLM | prompt-v4 | 173 | 165 | 0.954 (0.902–0.989) | 0.927 (0.883–0.975) | 0.940 (0.911–0.969) | 1.000 (1.000–1.000) |
| regex | regex-v4 | 132 | 98 | 0.742 (0.635–0.860) | 0.551 (0.441–0.642) | 0.632 (0.547–0.705) | 0.792 (0.667–0.917) |

Dev tuning history for the LLM prompt versions (all 48 dev documents; earlier prompt-v1/v2 recordings are not kept for replay): prompt-v1 F1 0.748 (P 0.824, R 0.685); prompt-v2 F1 0.806 (P 0.764, R 0.854, guidance-presence agreement 0.958); prompt-v3 F1 0.896 (P 0.898, R 0.893, guidance-presence agreement 1.000); prompt-v4 F1 0.940 (P 0.954, R 0.927, guidance-presence agreement 1.000). Tuning stopped at the four-version cap.

## Error analysis

Twelve concrete cases from the test split. "Reference" is the label the extraction was scored against; "LLM" and "regex" are what each source produced. Counts in brackets are total items for that document.

1. **LULU 2023-10-29 (`0001397187-23-000051`, `lulu-20231029xex991.htm`) — fiscal-year convention.** Reference [7 items]: the issuer calls the year ending 2028-01-28 "2023", but the guide numbers a fiscal year by the calendar year it ends in, so revenue/EPS are `FY 2024` and `Q 2024 Q4`; tax-rate assumptions 30 % and 29.5 % are `unspecified`. LLM [8 items]: same values and evidence but `FY 2023` / `Q 2023 Q4` throughout, tax items labelled `gaap`/`non_gaap` instead of `unspecified`, and a spurious `revenue` item for the multi-year "$12.5 billion by 2026" aspiration. Regex [4 items]: the four revenue/EPS ranges with the same wrong `2023` fiscal year. Why: both extractors copied the issuer's own year label instead of applying the end-year convention; the LLM also read the long-term target as guidance. This single document accounts for all 7 of the LLM's `wrong_period` errors.

2. **PG 2015-07-30 (`0000080424-15-000063`, `fy1415q4amj8-kexhibit991.htm`) — restatement is not new guidance.** Reference [1 item]: `eps_diluted`, `all-in GAAP EPS`, FY 2016, growth +53 % to 63 %, unit `percent`; the FY 2015 core EPS restatement to about $3.77 and the "low-single digits" qualitative outlook are excluded (annotator note). LLM [2 items]: the reference growth item is present and correct, plus a spurious `eps_adjusted` FY 2015 `core EPS` point estimate of $3.77. Regex [1 item]: the growth item with wrong period `FY 2015` — it parsed the comparison year in "versus fiscal year 2015" instead of the guidance year. Why: raised/restated wording and comparison years are the main period trap; the reference treats a restatement of a reported year as a change, not a level.

3. **BMY 2015-10-27 (`0000014272-16-000260`, `q42015ex991.htm`) — missed bullets and label paraphrase.** Reference [4 items]: FY 2016 GAAP EPS and non-GAAP EPS both $2.30–$2.40, gross margin 75–76 %, effective tax rate 21–22 %. LLM [2 items]: both EPS items with the right values but `metric_text="EPS"` for both, missing gross margin and tax rate. Regex [3 items]: only the non-GAAP EPS of the two EPS items, with wrong period `Q 2016 Q4`; the gross-margin bullet mapped to `revenue` (`metric_text="of revenues"`) instead of `gross_margin`; the tax-rate bullet matched on values with `basis=unspecified` (reference `non_gaap`); GAAP EPS missed. Why: the release states the two margins as short bullets outside the EPS table; the LLM skipped them, and regex caught them only through its sentence pattern and mis-mapped one label. The exact `metric_text` rule penalises the LLM's shared "EPS" label even though the values are right.

4. **DHR 2017-01-24 (`0001193125-17-006335`, `d328490dex991.htm`) — slide tables and mix percentages.** Reference [8 items]: revenue ~$17B, gross margin ~55 %, free cash flow ~$2.5B, FCF conversion >100 %, and four segment revenue amounts (~$5.3B, $5.0B, $2.8B, $3.7B) in `other`. LLM [18 items]: the headline items are present but with `basis=unspecified` instead of `gaap`/`non_gaap`, the four segment amounts are present, and ten spurious `other` items came from geography/business/mix share rows (ROW 7 %, NA 40 %, EU 24 %, HGM 29 %; Diagnostics 30 %, Dental 16 %, EAS 22 %, Life Sciences 32 %; Consumables 65 %, Equipment 35 %). Regex [0 items]. Why: slide bullets without an "expects/guidance" verb fall outside the regex cue patterns, while the LLM over-extracted every percentage in the slide; the reference treats segment revenue amounts as items but not shares of total. Its matched items also contribute four of the 85 wrong-basis pairs (for example FCF `unspecified` vs `non_gaap`).

5. **HWM 2020-04-23 (`0001157523-20-000509`, `a52203491ex99_1.htm`) — table columns and percent vs dollar.** Reference [27 items]: the largest document in the set, with prose guidance plus segment table columns (organic revenue ~$3,260M, segment organic revenues ~$1,656M/~$1,604M, segment margins 20.8 %/10.7 %, capex from the "Est." column). LLM [28 items]: most rows are present, but for `Organic revenue` it emitted the growth rate −6 % (percent) instead of the $3,260M revenue amount, matched the same key and failed both `low`/`high`; some non-GAAP segment items were labelled `gaap` and evidence was shortened. Regex [12 items]: read the prior-year comparative ("first quarter 2019") as the period for net income and operating income (`Q 2019 Q1`), graded segment items as `gaap` `operating_income`, and parsed "increase approximately 300 basis points … to approximately 20.8 %" as a 300 % operating margin rather than 20.8 %. Why: flattened two-column tables mix estimate and comparative columns, growth rates and dollar levels, and basis-point changes and resulting levels; both sources lose the context the reference annotator restored.

6. **NOW 2022-04-20 (`0001373715-22-000132`, `erq1fy22.htm`) — scaling in table rows.** Reference [14 items]: Q2 and FY 2022 guidance rows for GAAP/non-GAAP subscription revenues ($1,670–$1,675M and $7,025–$7,040M etc.), cRPO growth rates, margins and free cash flow. LLM [10 items]: the GAAP dollar ranges are right, but the non-GAAP subscription revenue rows became 29 % and 28.5 % point estimates (it took the adjacent growth-rate column; matched the `Non-GAAP subscription revenues` key with wrong bounds and qualifier), several GAAP lines are missing, and non-GAAP operating margin is labelled "Income from operations". Regex [6 items]: three reported Q1 2022 bullets were taken as guidance (spurious Q1 items), and the Q2/FY table rows were read as `$1,670–$1,675` *whole dollars* rather than millions — two matched pairs here count `wrong_scale` (and basis is `unspecified`; the other two `wrong_scale` pairs in the test split are in WCN 2022, where the table's thousands header was dropped and `$2,190,000` was parsed for $2.19 billion). Why: the table uses a "(in millions)" header and several side-by-side growth-rate columns; the regex row parser dropped the scale header and the LLM grabbed the wrong column.

7. **UNH 2016-04-21 (`0000731766-16-000065`, `q1exhibit991.htm`) — forward reconciliation table.** Reference [6 items]: revenue ~$182B, adjusted EPS $7.75–$7.95, cash flows from operations up to $10B (`at_most`), plus GAAP net earnings $6.95–$7.2B, adjusted net earnings $7.5–$7.75B and GAAP diluted EPS $7.20–$7.40 from the forward reconciliation table. LLM [3 items]: the three prose items only; the three table rows are missed, `metric_text` is "adjusted net earnings" instead of "adjusted net earnings per share", and cash flows are labelled `basis=gaap` instead of `unspecified`. Regex [1 item]: only revenue, with wrong period `Q 2016 Q1` because "first quarter results" in the preceding clause was parsed as the guidance period instead of "2016 revenues". Why: the numeric table rows are the only source of the net-income and GAAP EPS items and neither extractor returned them; regex also ignores a table with no cue verb.

8. **V 2014-07-24 (`0001193125-14-278926`, `d764163dex991.htm`) — basis, mapping and evidence granularity.** Reference [5 items]: five bulleted FY 2014 outlook items (free cash flow ~$5B, net revenue growth 9–10 %, client incentives ~17 %, tax rate 30–31 %, EPS growth 17.5–18.5 %), with basis `unspecified` on the two non-metric bullets and `eps_diluted` for EPS growth; each `evidence` is the multi-bullet block. LLM [5 items]: all five announcements with correct numbers, but tax rate `gaap` and client incentives `non_gaap` (reference `unspecified`), EPS growth mapped to `other` instead of `eps_diluted` (unit percent), and evidence shortened to one bullet each. Regex [0 items]. Why: basis is genuinely ambiguous when a bullet names a tax rate or incentive ratio; the guide says leave `basis=unspecified` when the sentence does not say. The short LLM evidence also makes the greedy matcher pair the reference Tax rate item (`other`, 30–31) with the LLM's `other` EPS-growth item (17.5–18.5) on shared multi-bullet tokens, producing one wrong-value matched pair (and leaving the LLM tax item spurious and the reference EPS item missed) — an effect of strict evidence equality and the matching tie-break, not a wrong extraction of the underlying numbers.

9. **HON 2018-04-20 (`0000930413-18-001358`, `c91058_ex99-1.htm`) — old vs new guidance columns.** Reference [6 items]: the updated second column of the table (sales $42.7–$43.5B, organic sales 3–5 %, segment margin 19.3–19.6 % as `operating_margin` `non_gaap`, EPS $7.85–$8.05, FCF $5.3–$5.9B) plus capex ~$0.9B from the FCF reconciliation table. LLM [5 items]: sales, organic growth, EPS and FCF from the new column are correct; segment margin was mapped to `other` instead of `operating_margin`; capex is missed. Regex [7 items]: read the first column for sales ($41.8–$42.5B), organic growth (2–4 %), EPS ($7.75–$8.00) and FCF ($5.2B–$5.9B), graded EPS as `gaap` instead of `eps_adjusted`, and added spurious `Expansion` (30–60 bps as USD) and `Earnings Growth` items. Why: the table shows prior and raised ranges side by side; the guide says record the current (raised) figure once. Regex takes the leftmost number; the LLM took the correct column but under-mapped segment margin and skipped the reconciliation line.

10. **NFLX 2019-01-17 (`0001065280-19-000040`, `ex991_q418.htm`) — prose vs table and exact labels.** Reference [13 items]: Q1 2019 forecast column of the table (revenue, operating income, net income, diluted EPS and the US/international streaming rows), plus operating margin 9 % for Q1 2019 and 13 % for FY 2019 from the prose (the annotator note says the table shows 8.9 %, prose was used). LLM [13 items]: all 13 keys and most values are present, but Q1 operating margin is 8.9 % from the table and fails the 0.5 % tolerance against 9.0; `metric_text` differs on eight items ("FX neutral" vs "revenue growth (FX neutral)", "US Streaming: Revenue" vs "US Streaming Revenue", case and punctuation), and six matched items differ in basis (the streaming revenue/profit/margin rows are `non_gaap` where the reference left them `unspecified`). Regex [0 items]. Why: the table's last forecast column and the prose target sentence are both valid sources; the LLM chose the table value the reference annotator overrode, and strict exact match penalises harmless-looking label edits. Regex's cue rules did not fire on this release's "forecast"/"targeting" phrasing and table layout.

11. **CDNS 2015-02-04 (`0000813672-15-000004`, `cdns242015ex9901.htm`) — forward reconciliation table missed by both.** Reference [11 items]: Q1 and FY 2015 revenue, GAAP and non-GAAP EPS, two tax-rate/assumption items, and four net-income items (GAAP and non-GAAP, Q1 and FY) that appear only in the forward reconciliation table. LLM [7 items]: the prose revenue/EPS/tax items and the non-GAAP tax rate are present, with three `metric_text` differences on EPS labels ("net income per diluted share" vs "net income per diluted share on a GAAP basis"), but all four table-only net-income items are missed. Regex [6 items]: the six prose revenue/EPS items (one EPS label includes the leading clause "On a GAAP basis…"), with all four net-income items and the non-GAAP tax-rate item missed. Why: the table's rows carry labels and two forecast columns; neither source reads the reconciliation table to turn its GAAP/non-GAAP net-income lines into separate items, and the reference does.

12. **CRON 2022-05-12 (`0001656472-22-000092`, `pressreleaseq12022.htm`) — document-level presence.** Reference [0 items, `has_guidance=false`]: the "$20 to $25 million in initially identified savings" from a strategic realignment is a cost-saving change, not a level of a financial metric (annotator note). LLM [1 item]: emitted a FY 2022 `other` range of $20–$25M for "initially identified savings" — one of the three test documents where the LLM's guidance-presence call disagrees with the reference (the other two are TSNDF's G&A savings and HIVE's multi-year ARR targets). Regex [0 items]. The same boundary cuts the other way: regex predicted items on three reference-negative documents (MU, GTE, MCD), while missing items on many reference-positive table documents (e.g. V, TJX, DHR, NFLX). Presence agreement is 0.973 for the LLM and 0.821 for regex.

## Cost of the recording run

The final evaluation itself makes **0 provider requests and uses 0 tokens**: it replays the 112 committed test recordings from `tests/fixtures/guidance/raw/` in `recorded` mode through httpx-free cache reads, and the regex baseline is local. No key is needed.

The recording run that produced the committed responses (issue #171, PR #175; session of 2026-12-27) used the owner's endpoint and is summarised here; the token counts below are read from the committed response bodies, which store only `content`, `finish_reason`, `prompt_tokens` and `completion_tokens` (never the model id):

| recording set | stored responses | prompt tokens | completion tokens | total tokens |
|---|---:|---:|---:|---:|
| test split, `prompt-v4` | 112 | 745,254 | 484,952 | 1,230,206 |
| dev split, `prompt-v4` | 48 | 324,886 | 190,448 | 515,334 |
| dev split, `prompt-v3` | 48 | 314,470 | 184,883 | 499,353 |
| dev split, `prompt-v2` (48 committed; 2 recorded that session) | 48 | 231,134 | 207,942 | 439,076 |
| **all recordings in `tests/fixtures/guidance/raw/`** | **256** | **1,615,744** | **1,068,225** | **2,683,969** |

The 12 fixture-issuer responses used by the offline build live under `tests/fixtures/sec/raw/llm/` and add 75,755 prompt + 19,295 completion = 95,050 tokens (not part of the gold-set cache total above).

Session accounting from issue #171: **231 API requests** in total — 222 stored recordings (2 prompt-v2 dev, 48 prompt-v3 dev, 48 prompt-v4 dev, 112 prompt-v4 test and 12 fixture-issuer documents) plus 8 rejected empty/truncated responses that were re-requested plus 1 diagnostic request. The 222 stored recordings from that session contain **1,469,929 prompt + 884,316 completion = 2,354,245 tokens**; the 210 gold-set recordings among them (dev plus test) contain 1,394,174 prompt + 865,021 completion = 2,259,195 tokens; the 112 test recordings alone contain the 1,230,206 tokens in the table. Rejected/truncated attempts consumed tokens that were not stored or counted (notably ENB repeatedly hit the earlier 16,384 output cap before it was raised). The committed `tests/fixtures/guidance/raw/` manifest retains 48 prompt-v2 dev recordings, 48 prompt-v3 dev, 48 prompt-v4 dev and 112 prompt-v4 test; only the current `prompt-v4` recordings replay under the current request keys. The full-universe live extraction is a separate run recorded in `reports/guidance-live-run.json` (2,842 documents, 2,847 requests, 19,451,201 prompt + 12,753,791 completion tokens, 11,739 kept items).

## What the numbers do and don't support

**What they support.** On the 112-document test split, the `prompt-v4` extractor's items agree with the reference labels substantially more often than the deterministic `regex-v4` baseline: F1 0.851 vs 0.410, precision 0.829 vs 0.492 and recall 0.875 vs 0.351, with non-overlapping 95 % bootstrap intervals for F1 (0.798–0.900 vs 0.333–0.484). Two cautions sit next to those headline F1 values: matching ignores `basis` and the LLM's `basis` agrees on only 0.735 of matched items (85 wrong-basis cases), so GAAP/non-GAAP labels need care; and agreement fell from dev to test (LLM 0.940 to 0.851, regex 0.632 to 0.410), so the dev numbers were optimistic from tuning. Document-level guidance-presence agreement is 0.973 vs 0.821. The matched-pair field rates show the LLM is near-perfect on the structured key fields (`metric`, period, year, quarter all 1.000) and weaker on values (`low` 0.919, `high` 0.922), `basis` (0.735) and verbatim fields (`metric_text` 0.670, `evidence` 0.555); regex is weaker on every field except `basis` (0.791, but on only 129 matched pairs). The dev split shows the same ordering, but dev is tuning data.

**What they do not support.** Every score is agreement with a **reference set produced by an LLM annotator and not reviewed by a person** (decision U-3). It is not accuracy against human judgement, and the deviation from FR-3.2's "hand-labeled" requirement is a real limitation, not a wording change. Agreement between two models can share the same blind spots: an annotator and extractor that both favour a table column, a basis convention or the same definition of guidance will agree even when both differ from a human reader. The annotator notes show several genuine judgement calls (basis on tax rates and margins, segment revenue vs mix, raised/old columns, prose vs table values), and 92 of 160 documents carry such a note; a different human annotator could move several scores by more than one document.

The rest of the limits:

- **Small, stylised sample.** 112 test documents from 77 issuers (160/110 overall), at most two documents per issuer, all US or Canadian large-universe filers, 2014–2026; it is not a random sample of all SEC filers or all years. Intervals are over documents only and are wide: roughly ±0.05 on the LLM F1 and ±0.08 on regex F1. Per-field rates condition on the matched pairs (321 and 129), have no intervals, and rare fields have very few pairs.
- **Matching and exact-match artefacts.** The item key is strict: a right figure under the wrong fiscal-year convention (LULU) or a right item with the wrong metric mapping (V, HON) cannot match. Greedy evidence-overlap matching can pair two items that share a long reference evidence block (V). `evidence` must match the reference string exactly even though it is a substring guard, and `metric_text` must be verbatim even when the LLM paraphrases the same label; both penalise otherwise correct items. `low`/`high` uses a 0.5 % relative tolerance, so a 9 % prose margin and an 8.9 % table margin are a mismatch (NFLX). Error-kind counts overlap and are diagnostics, not a clean error taxonomy.
- **One extractor configuration, one run.** The LLM scores come from the shipped `prompt-v4` at temperature 0 on one configured provider endpoint; the model id is deliberately absent from the repository and from the stored responses, so the result is the agreement of that configuration, not of a named model or of LLM extraction in general. There is one response per document (no sampling variance), the test split was scored once and never tuned on, and prompt-v1/v2 recordings were removed or are stale, so earlier dev numbers cannot be replayed from the current fixture.
- **Regex baseline is a lower bound, not a fair fight.** `regex-v4` is deliberately deterministic and tuned on dev; it has no table reader and no semantic mapping, so it misses whole table documents (V, DHR, NFLX). Its 0.410 F1 should not be read as the best a pattern system could do.
- **Cost covers the gold-set recording, not a production run.** The token numbers are from the gold-set dev/test recording session; the separate live extraction cost (2,842 documents, 2,847 requests, about 32.2 M tokens) is in `reports/guidance-live-run.json` and its own report. The snapshots are point-in-time recordings; re-running the evaluation from them reproduces the same scores and makes no network call.

## Reproduction

All commands below run offline from a fresh checkout with no key and no network access (the LLM source reads only `tests/fixtures/guidance/raw/`):

```bash
uv sync --frozen

# Final test evaluation: replays the 112 committed prompt-v4 recordings, runs regex-v4, writes the report
uv run edgarpit eval-guidance \
  --gold tests/fixtures/guidance/gold.jsonl \
  --docs tests/fixtures/guidance/docs \
  --source both --split test --final \
  --recorded tests/fixtures/guidance/raw \
  --out reports/

# Drift guard: re-runs the evaluation and asserts reports/guidance-eval.json and the Markdown tables
uv run pytest -q tests/test_guidance_eval_report.py

# Dev tuning numbers (tuning data only, not held-out)
uv run edgarpit eval-guidance \
  --gold tests/fixtures/guidance/gold.jsonl \
  --docs tests/fixtures/guidance/docs \
  --source both --split dev \
  --recorded tests/fixtures/guidance/raw \
  --out /tmp/ep-dev

# Reference-set schema, evidence and count check
uv run edgarpit label --check --gold tests/fixtures/guidance/gold.jsonl
```

The final run's `run.timestamp` and `run.git_sha` record when and from which code commit the report was produced; `tests/test_guidance_eval_report.py` compares every other field of `reports/guidance-eval.json` (and the Markdown tables after masking those two volatile fields) so the committed report cannot drift from the code or the recordings.

## Key decisions and reasoning

- **Reference labels, disclosed (U-3).** The owner chose to keep the 160 labels and disclose their provenance plainly instead of waiting for human review; every document and table therefore says "agreement with the reference labels", never accuracy, and records the deviation from FR-3.2.
- **Split by issuer, not by document (A-48).** Two documents from the same issuer are not independent and share house style; putting an issuer wholly in `dev` or `test` prevents tuning from leaking into the held-out set. The dev/test ratio is about 30/70 to keep the test estimate tighter while still having enough tuning documents.
- **Deterministic sample with a seed (A-48).** The sample is a pure function of the live build and `20261221`; anyone can rebuild it from the database, and stratification plus Canadian reservations avoid an all-US or all-recent sample.
- **Matching by key, then evidence overlap (A-49).** `(metric, period_type, fiscal_year, fiscal_quarter)` is the A-45 identity; evidence token overlap is only a deterministic tie-break among otherwise identical keys. One-to-one matching prevents one prediction from claiming two reference items.
- **Bootstrap over documents (A-49).** Items within one press release are correlated, so resampling documents rather than items gives honest intervals; seed 0 and 1,000 resamples make them reproducible.
- **Replay only (A-49).** The final numbers must come from committed recordings so the report is reproducible offline and cannot change with an endpoint; the final run records versions and a timestamp so the exact shipped state is auditable.
- **Dev numbers kept visible (A-49).** The report labels dev as tuning data and records the prompt-version history, because the test split was opened once and cannot be re-tuned.

## Deviations from the plan

- **FR-3.2 "hand-labeled" is not met.** The 160 labels were produced by an LLM annotator and not reviewed by a person (U-3); the repository calls them the reference set and reports agreement, not accuracy.
- **The final command takes explicit paths.** The acceptance command is written in shorthand; `eval-guidance` requires `--gold` and `--docs`, so the committed report was produced with `--gold tests/fixtures/guidance/gold.jsonl --docs tests/fixtures/guidance/docs` as shown above.
- **Only two prompt versions remain replayable.** The 16,000-character selection budget changed the request keys, so the 48 prompt-v1 recordings were dropped and prompt-v2 dev recordings no longer replay under the current key (issue #171); their reported dev scores are kept in the history table, and the shipped `prompt-v4` and dev/test recordings are complete.
- **`reports/` gained the final evaluation beside the live-run record.** The earlier live extraction wrote `reports/guidance-live-run.json`; this epic adds `reports/guidance-eval.json` and `reports/guidance-eval.md` without changing the live-run file.

## Known limitations and deferred items

- **No human review of the reference set.** A human audit of a sample of the 160 labels is the obvious next step; until then every number is agreement with an LLM annotator's reference labels and can share its blind spots.
- **Shared table failures.** Both sources miss forward reconciliation table rows (UNH, CDNS) and misread side-by-side columns (NOW, HON, HWM); a table-aware extractor or prompt improvement is future work and must be tuned on `dev` only.
- **Strict evidence and metric_text equality.** The committed metrics penalise shorter valid evidence spans and paraphrased labels; an overlap or normalised-label metric would be more forgiving, but changing the A-49 contract needs a new decision and a new final evaluation.
- **No intervals on per-field rates or on differences between sources.** The bootstrap covers item precision/recall/F1 and guidance-presence agreement only, not paired source differences or field exact-match rates.
- **Rare metrics and cells are small.** `net_income`, `free_cash_flow`, `gross_margin` and non-USD units have few test items; per-metric conclusions would be noisy.
- **One provider configuration and one prompt version.** The scores describe `prompt-v4` on the owner's configured endpoint, not a comparison of models or of prompting strategies; the live run's 2,842-document output is not scored here.
- **The regex baseline is intentionally simple.** It is a deterministic regression baseline, not a contender; it reads prose cues and simple table rows but has no reconciliation-table reader or layout model.
