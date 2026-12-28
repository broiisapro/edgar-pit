# edgar-pit v2.0.0 — forward guidance extraction and its evaluation

This release closes Phase 3. The dataset still follows one rule — a value is
known at time `t` only if the filing that carried it was accepted at or before
`t` — and now adds a third question under it: **what forward guidance did the
company issue?** It extracts quantified forward-looking guidance from Item 2.02
press releases with an LLM extractor or a deterministic regex baseline, stores
every item with its filing's acceptance time, and publishes the reference-set
evaluation and the full-universe live run.

The full live-run numbers are recorded in
[`docs/epic-08-guidance-extraction.md`](epic-08-guidance-extraction.md) and
[`reports/guidance-live-run.json`](../reports/guidance-live-run.json); the full
evaluation, error analysis and reproduction commands are in
[`docs/epic-09-evaluation.md`](epic-09-evaluation.md). This note describes what
the release contains and how to use it.

**Reference-labels disclosure (decision U-3).** The evaluation labels are a
**reference set produced by an LLM annotator (a different model from the
extractor under evaluation) and not reviewed by a person**. Every score is
**agreement with those reference labels**, never accuracy against human
judgement; agreement between two models can share the same blind spots. This
release therefore does **not** meet PRD FR-3.2's "hand-labeled" requirement;
that deviation is recorded here and in the evaluation document. No vendor or
model names appear in the repository, the fixtures or the reports.

## What this release adds

### Forward guidance records

`main.guidance_pit` holds one row per extracted forward-guidance item from an
Item 2.02 press release (`EX-99.1` exhibit of an 8-K carrying Item 2.02):

- the filing identity (`cik`, `ticker`, `accession`, `document`) and the
  filing's `acceptance_ts` / `ts_imputed` — the only thing that decides when
  the guidance is known;
- the source (`llm` or `regex`) and its `extractor_version` (`prompt-v4` or
  `regex-v4`), with `item_no` in document order;
- the A-45 guidance content: canonical `metric` and the document's own
  `metric_text`, `basis` (`gaap`, `non_gaap` or `unspecified`), `period_type`
  (`FY` or `Q`), `fiscal_year`, `fiscal_quarter`, the bounds `low`/`high` in
  whole units or percent points (a point estimate has `low = high`; an open end
  has one null bound), `qualifier` (`range`, `point`, `approximately`,
  `at_least` or `at_most`), `unit`, `currency` (null for `percent`) and the
  verbatim supporting `evidence` (1–500 characters, a substring of the cleaned
  text).

Two sources ship over the same cleaned text:

- **LLM extractor (`prompt-v4`)** — versioned prompt, strict JSON parsing, a
  shared normaliser and an evidence guard that drops any item whose evidence is
  not a substring of the document. It reads a Chat-Completions-compatible
  endpoint configured through `LLM_*` settings, or replays recorded responses
  from the raw cache with no endpoint or key (recorded mode, the default).
- **Regex baseline (`regex-v4`)** — deterministic, no network or endpoint,
  prose and simple table extraction with the same normaliser and evidence
  bounds. It is a baseline and a lower bound, not a competitor to the LLM path.

`raw.guidance` is part of the raw cache-derived build, so `build` stays a pure
function of the raw cache: the regex baseline runs over the `EX-99.1` documents
in `main.filings_text` and the LLM source replays cached responses whose request
key matches the current `prompt-v4` and document text. `raw.guidance` and
`main.guidance_pit` have key `(accession, document, source, item_no)` and the
usual uniqueness, enum, bound, currency and no-lookahead dbt tests.

### Evaluation against the reference set

The evaluation set is 160 press releases sampled deterministically (seed
`20261221`) from the live build's Item 2.02 `EX-99.1` documents accepted
2014-06-01 or later: at most two per issuer, spread over years, all Canadian
issuers that file 8-Ks included, split by issuer into `dev` (48 documents, 33
issuers) and `test` (112 documents, 77 issuers) with no issuer in both. The
160 labels were produced by an LLM annotator and not reviewed by a person
(decision U-3); PRD FR-3.2's "hand-labeled" requirement is not met.

On the held-out test split (112 documents, 367 reference items), using the
shipped `prompt-v4` and `regex-v4` versions and scoring one-to-one item
matching by `(metric, period_type, fiscal_year, fiscal_quarter)`:

| source | version | predicted items | matched | precision | recall | F1 (95 % CI) | guidance-presence agreement |
|---|---|---:|---:|---:|---:|---:|---:|
| LLM | prompt-v4 | 387 | 321 | 0.829 | 0.875 | 0.851 (0.798–0.900) | 0.973 |
| regex | regex-v4 | 262 | 129 | 0.492 | 0.351 | 0.410 (0.333–0.484) | 0.821 |

These are **agreement with the reference labels, not accuracy against human
judgement**. Two cautions sit next to the headline F1: item matching ignores
`basis`, and the LLM's `basis` agrees on only 0.735 of matched items (85
wrong-basis cases), so GAAP/non-GAAP labels need care; and agreement fell from
dev to test — LLM F1 0.940 to 0.851 and regex 0.632 to 0.410 — so the dev
numbers were optimistic from tuning. The 95 % intervals are 1,000-resample
bootstrap intervals over documents with seed 0; the full per-field table, the
12-case error analysis and the recording cost (231 API requests, 2,354,245
stored tokens for the session; test recordings 745,254 prompt + 484,952
completion tokens) are in
[`docs/epic-09-evaluation.md`](epic-09-evaluation.md).

### Full-universe live run

The full-universe extraction covers Item 2.02 press releases accepted
2022-01-01 or later in the 250-issuer universe:

- **2,842** eligible documents (from 3,147 Item 2.02 filings since 2022, 156
  issuers) — all selected under the 3,000-request cap, 100 % covered by LLM
  output; **1,952** documents have LLM items and 890 have none.
- LLM: **2,847 requests**, **11,739 rows** kept, **288 dropped** (129 with no
  evidence substring, 159 invalid), **0 failures**; second run 2,842 documents,
  **0 requests**, 2,842 cached. Tokens: 19,451,201 prompt + 12,753,791
  completion = 32,204,992 (average 11,331.8 per document).
- Regex dry run over the same 2,842 documents: 0 requests, 9,101 items. The
  database holds 31,131 guidance rows in total: 11,739 LLM + 19,392 regex (the
  build's regex baseline covers all 6,605 eligible `EX-99.1` documents across
  all years, not only the since-2022 selection).
- QA: exit 0, 0 evidence-missing rows, 0 `low > high` violations, and 1,598
  unit/metric inconsistencies reported (mostly percent growth guidance mapped
  to level metrics).
- Scale: database 811 MB, release 208 MB in 11 files, 2,842 cached LLM
  responses. Timings and the five truncation retries (cap raised from 32,768 to
  65,536 output tokens) are in [`reports/guidance-live-run.json`](../reports/guidance-live-run.json).

## New tables, files and commands

**Raw staging (`raw` schema):**

| table | one row per | key |
|---|---|---|
| `raw.guidance` | extracted guidance item | `(accession, document, source, item_no)` |

**Queryable models (`main` schema):**

| model | contents |
|---|---|
| `main.guidance_pit` | `raw.guidance` plus `ticker` from `raw.universe` (left join on `cik`) |

**Release files.** A v2.0.0 database exports **nine** Parquet files plus
`manifest.json` and the slim `explorer.duckdb` database (the v1.1.0 eight plus
`guidance.parquet`):

```
fundamentals_pit.parquet      fundamentals_pit_usd.parquet
ratios_pit.parquet            filings_text.parquet
events_8k.parquet             fx_daily.parquet
filings.parquet               facts_raw.parquet
guidance.parquet              manifest.json
explorer.duckdb
```

`manifest.json` keeps `build_timestamp`, `database` and `sec_fetch_range`, and
its `explorer_database` entry records the explorer database's file name,
`bytes`, `sha256` and materialised tables. The release also attaches
`edgarpit.duckdb`, `build-info.json` and `SHA256SUMS`.

**Weekly data releases carry regex guidance only.** The scheduled workflows
have no `LLM_*` settings and the Actions cache holds no recorded LLM responses,
so a `data-YYYY-MM-DD` release contains regex guidance rows only. The v2.0.0
release is built from the live cache and contains both LLM and regex rows;
filter on `source` when comparing a weekly release with this note.

**Read surface additions:** `query.guidance(identifier, asof_ts, *, metric=None,
source="llm", db=None)`, `GET /guidance` (same filters; 404 unknown issuer, 422
bad arguments, 501 on a database without the model), a conditional Guidance
panel and source switch in the explorer, and the CLI commands `guidance`,
`extract-guidance`, `eval-guidance` and `label`. `rawcache verify` and the
fetchers understand absent 404 manifest rows and `--recheck-absent`
(decision A-52), which keeps pre-2014 filing indexes from costing requests on
every refresh.

## How to get the data

**Offline, from the bundled fixtures** — no network, no SEC or LLM key:

```bash
git clone https://github.com/broiisapro/edgar-pit.git
cd edgar-pit
uv sync --frozen
uv run edgarpit build --offline --fixtures tests/fixtures/sec --out ./build
uv run edgarpit guidance --db ./build/edgarpit.duckdb --ticker SHOP \
    --asof 2025-08-07T00:00:00Z --metric revenue --json
uv run edgarpit eval-guidance --gold tests/fixtures/guidance/gold.jsonl \
    --docs tests/fixtures/guidance/docs --source both --split test --final \
    --recorded tests/fixtures/guidance/raw --out reports/
uv run edgarpit export --db ./build/edgarpit.duckdb --out ./release
```

The fixture build derives 19 guidance rows (11 LLM + 8 regex) from the 12
recorded fixture-issuer responses and the regex baseline; the evaluation
replays the 112 committed `prompt-v4` test recordings and runs `regex-v4`
without a key.

**Live extraction with your own LLM endpoint.** Copy `.env.example` to `.env`
and set `LLM_BASE_URL`, `LLM_MODEL` and `LLM_API_KEY` (optional
`LLM_EXTRA_HEADERS` JSON object and `LLM_TIMEOUT_SECONDS`, default 300 s). The
model id stays in `.env` and is never stored or named in the repository; any
Chat-Completions-compatible endpoint works. `record` and `live` call the
endpoint and cache responses (at most 1 request per second, retries on 5xx and
one short retry on 429); `recorded` is the default and needs no key:

```bash
uv run edgarpit extract-guidance --db ./build/edgarpit.duckdb --data ./data \
    --source llm --mode record
uv run edgarpit build --data ./data --out ./build
```

`--source regex` is a local dry run; `edgarpit build` derives `raw.guidance`
from the cache. See [`docs/epic-08-guidance-extraction.md`](epic-08-guidance-extraction.md)
for the full workflow and the live-run numbers.

## Compatibility

- **Earlier databases still read.** A v1.0.0 or v1.1.0 database has no
  `main.guidance_pit`; `query.guidance` raises `query.MissingTableError` naming
  the table, `GET /guidance` answers **501** with that message, the explorer
  hides the Guidance panel and renders as before, and the export continues to
  write exactly the files it wrote before. Phase 3 dbt tests do not require
  guidance rows.
- **Phase 1 and Phase 2 outputs are unchanged.** The five v1.0.0 Parquet files
  are byte-identical with and without the Phase 3 tables; the Phase 2 files
  keep their contracts, and a Phase 2 database still exports its eight Parquet
  files plus `explorer.duckdb`. The export is byte-deterministic for a fixed
  database; only `manifest.json` time/fetch fields change between exports.
- **Additive interfaces.** `raw.guidance` and the `llm` raw-cache endpoint are
  new; `rawcache verify` accepts the new absent rows; `llm` settings and
  `--recheck-absent` are optional; `GuidanceResult`/`GuidanceResponse` are new
  response shapes. Existing commands, signatures and REST endpoints keep their
  behaviour. `extract-guidance`'s recorded mode is the default.
- **Python and dbt versions.** Python 3.12 with the committed `uv.lock`;
  dbt-core 1.12 and dbt-duckdb 1.11 remain pinned. No new service or
  credential is required for an offline build; live extraction needs a
  Chat-Completions-compatible endpoint and key in `.env`.

## Known limits

- **Reference labels are not human-reviewed.** The labels are a reference set
  produced by an LLM annotator and not reviewed by a person (decision U-3);
  all scores are agreement with those labels, never accuracy against human
  judgement, and agreement between two models can share the same blind spots.
  PRD FR-3.2's "hand-labeled" requirement is not met. The evaluation is 160
  documents from 110 large-universe issuers (2014–2026) split by issuer; 92
  documents carry annotator notes recording judgement calls. Strict exact
  match on `evidence`/`metric_text`, exact item keys and greedy evidence
  matching penalise some correct extractions, and per-field rates have no
  confidence intervals. A human audit is future work.
- **Scope is Item 2.02 press releases.** Other exhibits, primary 8-K text and
  other items are not extracted. The live run covers 2022-01-01 onward in the
  250-issuer universe; older filings and other filers are not covered. 890 of
  2,842 selected documents produced zero LLM items, and 288 LLM items were
  dropped (129 no evidence, 159 invalid).
- **Guidance table coverage and quirks (checked on the live export).** LLM
  rows cover 130 of the 250 issuers and only releases accepted since
  2022-01-01 (earliest 2022-01-11); regex rows cover 136 issuers and releases
  since 2014-06 (earliest 2014-06-12). **179 regex rows** carry a fiscal year
  more than one year before the filing year (as early as 1928), so filter
  regex rows by year. **Growth guidance is stored under `revenue`/`eps_*`
  with `unit = 'percent'`** (live export: 932 `revenue`, 165 `eps_diluted`
  and 246 `eps_adjusted` rows — 1,343 total), so always filter on `unit`. At
  least one LLM row is mis-typed: BLCO `0001860742-23-000012`
  (`ex991q1-2023.htm`) stores "Adjusted EBITDA (non-GAAP)" of $700–$750
  million as `metric = 'eps_adjusted'` with `unit = 'USD/shares'`, so guard
  `eps_adjusted` queries for this case.
- **One configured endpoint and one prompt version.** No vendor or model name
  is stored; the scores describe the shipped `prompt-v4` / `regex-v4` versions
  and recorded responses, not a named model or LLM extraction in general. The
  model is configurable through `LLM_*`; a cached response is keyed without
  the model id, so a changed model reuses existing recordings unless a
  separate cache root is used. `prompt-v1`/`prompt-v2` dev recordings are
  removed or no longer replay; there is one response per document at
  temperature 0 and no sampling variance.
- **Regex is a deterministic lower bound.** It has no reconciliation-table
  reader and misreads some side-by-side columns, scales and comparison years;
  its 0.410 test F1 is agreement with the reference labels, not a ceiling.
- **QA reports unit/metric inconsistencies without failing.** The live build
  has 1,598 rows where QA's metric/unit family rule flags percent growth
  guidance mapped to a level metric; evidence-missing and `low > high` are zero
  and QA exits 0. A growth-metric model would need a contract revision.
- **Scale and cost.** The live run used 2,847 requests and 32.2 M tokens for
  2,842 documents, produced an 811 MB database and a 208 MB release (11 files),
  and kept 2,842 cached responses. The API and explorer remain single-process
  development services without authentication, pagination or rate limiting;
  guidance freshness depends on the last build.
- **Legacy release notes note.** The v1.1.0 release stated "No LLM extraction";
  v2.0.0 supersedes that line with the guidance tables and commands above.

## Data, licence and credit

Fundamentals and events are public records from SEC EDGAR, redistributed under
the SEC's fair-access terms. Exchange rates are published by the Bank of Canada;
8-K text and press releases are SEC EDGAR public records. The code in this
repository is MIT licensed. Neither the SEC nor the Bank of Canada endorses
this dataset. Evaluation labels are the disclosed reference set of decision
U-3.

## Read more

- [`docs/epic-08-guidance-extraction.md`](epic-08-guidance-extraction.md) — the guidance record, provider, prompt, normaliser, regex baseline, storage, read surface, QA and live run.
- [`docs/epic-09-evaluation.md`](epic-09-evaluation.md) — the reference set, matching rules, final test results, error analysis, cost and reproduction commands.
- [`docs/architecture.md`](architecture.md) — the data model, column contracts, raw cache and query semantics.
- [`docs/operations.md`](operations.md) — enabling, running and debugging the scheduled workflows.
