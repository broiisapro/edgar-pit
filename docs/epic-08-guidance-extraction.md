# Epic 08 — Guidance extraction

## Goal

Phase 1 and Phase 2 made the point-in-time fundamentals, 8-K events and 8-K text readable. This epic turns the press releases inside those filings into a structured, point-in-time record of **forward guidance**: the quantified predictions a company makes about its own future results (revenue, EPS, margins, capex and the other A-45 metrics). Every extracted item is a row in `raw.guidance` / `main.guidance_pit` and is known at its filing's `acceptance_ts` and at no earlier time; the fiscal year, quarter and period type describe what the guidance is *about*, never when it became public.

The epic ends when:

- the guidance record, provider, extractor, normaliser, regex baseline, storage model, read surface, reference set, evaluation and live run exist under the frozen contracts A-45 to A-50 (issues #145/#150, #153/#156, #154/#155, #158/#162, #160/#163, #165/#166, #169/#173, #146/#149, #159/#164, #167/#170, #152/#157, #171/#175, #172/#174, #179/#180);
- `build` derives `raw.guidance` from cached LLM responses and the deterministic regex baseline, and dbt builds `main.guidance_pit` (decision A-37; issue #165, PR #166);
- the Python API, REST, explorer, export and QA expose guidance, including `guidance.parquet` and the slim `explorer.duckdb` (decision A-50; issue #169, PR #173; decision A-51; issue #148, PR #161);
- the full-universe live run has extracted guidance from every eligible Item 2.02 press release accepted since 2022-01-01, recorded in [`reports/guidance-live-run.json`](../reports/guidance-live-run.json) (issue #179, PR #180);
- the evaluation harness and final evaluation document describe agreement with a reference set produced by an LLM annotator and not reviewed by a person (decision U-3; decisions A-48/A-49; issue #181, PR #182).

The full evaluation numbers, error analysis and reproduction commands are in [`docs/epic-09-evaluation.md`](epic-09-evaluation.md). The rest of this document describes what shipped for Phase 3, the decisions behind it and the live run's numbers.

## What guidance extraction is

Only **press releases** are in scope: the `EX-99.1` exhibit of an 8-K filing that carries Item 2.02 (results of operations and financial condition). `raw.guidance` records one item per extracted forward-guidance statement. A row is known at its filing's `acceptance_ts` (copied from `raw.filings`, with `ts_imputed`); no date inside the document and none of the fiscal-period fields decide when it was public.

`edgarpit build` derives `raw.guidance` from the cache: the regex baseline runs over every `EX-99.1` document in `main.filings_text`, and for the LLM source the build computes the request key for the current `PROMPT_VERSION` over the same text and replays any cached response that matches. `fetch-text --items 2.02` puts Item 2.02 press releases into the cache; `extract-guidance` selects Item 2.02 filings from the database and, in `record`/`live` mode, records new LLM responses under the `llm` raw-cache endpoint. The database stays a pure function of the raw cache (decision A-37).

## The guidance record (decision A-45; issue #145, PR #150)

`raw.guidance` is part of the staging contract in `edgarpit/schemas.py`: `GuidanceSchema` validates it, `SCHEMAS`/`COLUMNS`/`DUCKDB_TYPES` describe it, and `tests/fixtures/staging/guidance.csv` mirrors its columns. `load.load_tables` validates the six raw tables (`filings`, `events_8k`, `facts_raw`, `filings_text`, `fx_daily`, `guidance`) and replaces them in one transaction; an invalid frame leaves the database untouched.

| column | type | meaning |
|---|---|---|
| `cik` | VARCHAR(10) | zero-padded issuer CIK |
| `accession` | VARCHAR | filing accession `NNNNNNNNNN-YY-NNNNNN` |
| `document` | VARCHAR | the `EX-99.1` file name |
| `acceptance_ts` | TIMESTAMPTZ | copied from `raw.filings`; the only thing that decides when the item is known |
| `ts_imputed` | BOOLEAN | copied from `raw.filings` |
| `source` | VARCHAR | `llm` or `regex` |
| `extractor_version` | VARCHAR | prompt or pattern-set version (`prompt-v4`, `regex-v4`) |
| `item_no` | INTEGER | 1-based order within the document for that source |
| `metric` | VARCHAR | `revenue`, `eps_diluted`, `eps_adjusted`, `gross_margin`, `operating_margin`, `operating_income`, `net_income`, `ebitda_adjusted`, `capex`, `free_cash_flow`, `other` |
| `metric_text` | VARCHAR | the document's own label, verbatim |
| `basis` | VARCHAR | `gaap`, `non_gaap` or `unspecified` |
| `period_type` | VARCHAR | `FY` or `Q` |
| `fiscal_year` | INTEGER | fiscal year in the issuer's calendar (year in which it ends) |
| `fiscal_quarter` | INTEGER NULL | 1-4 for a quarter; null exactly when `period_type = 'FY'` |
| `low` | DOUBLE NULL | lower bound in whole units, or percent points (`42.5` = 42.5 %); null for an open end |
| `high` | DOUBLE NULL | upper bound; a point estimate has `low = high`; null for an open end |
| `qualifier` | VARCHAR | `range`, `point`, `approximately`, `at_least` or `at_most` |
| `unit` | VARCHAR | `USD`, `CAD`, `USD/shares`, `CAD/shares` or `percent` |
| `currency` | VARCHAR NULL | `USD` or `CAD`; null exactly when `unit = 'percent'` |
| `evidence` | VARCHAR | verbatim sentence from the cleaned text, 1-500 characters, a substring of it |

Key: `(accession, document, source, item_no)`. Amounts are whole units (never thousands or millions) and percentages are percent points; a range has `low` and `high`, a point estimate or approximate figure has `low = high`, and an open end leaves the opposite bound null. Schema checks enforce the enums, `item_no >= 1`, `fiscal_quarter` 1-4 and null exactly for `FY`, `low <= high` when both bounds are present, `currency` null exactly for `percent`, and evidence length 1-500.

`main.guidance_pit` is the dbt model `transform/models/guidance_pit.sql`: `raw.guidance` with `ticker` attached from `raw.universe` by a left join on `cik` (one `VARCHAR NULL` column; a CIK outside the universe keeps a null ticker), same rows and key. Its schema tests cover every column and the unique key `(accession, document, source, item_no)`; singular tests in `transform/tests/` enforce the A-45 rules (`assert_guidance_currency_matches_unit`, `assert_guidance_evidence_length`, `assert_guidance_fiscal_quarter_matches_period_type`, `assert_guidance_low_le_high`, `assert_guidance_no_lookahead`). The no-lookahead test has a test-only `inject_future_guidance` build variable that adds a row with a future `acceptance_ts`; the build must fail that test, proving the check catches lookahead.

## LLM provider and recorded responses (decision A-46; issue #154, PR #155)

`edgarpit/llm/provider.py` is a synchronous Chat-Completions-compatible client over `httpx` with the repository's limiter and `tenacity` retries. Its public contract is `Message(role, content)`, `LLMResponse(content, finish_reason, prompt_tokens, completion_tokens)`, `ProviderMode = Literal["recorded", "record", "live"]`, `LLMProvider`, `request_key`, `LLMProviderError`, `LLMAllowanceExhaustedError` and `MissingRecordingError`.

### Settings and why the model is configurable and never named

The provider reads its settings from the environment through `edgarpit.config.Settings` and `.env`; nothing is hardcoded:

- `LLM_BASE_URL` — base URL of a Chat-Completions-compatible endpoint;
- `LLM_MODEL` — the model id to send;
- `LLM_API_KEY` — a `SecretStr`, never logged, never stored and never included in a representation;
- `LLM_EXTRA_HEADERS` — optional JSON object of extra header names and values;
- `LLM_TIMEOUT_SECONDS` — optional per-request timeout in seconds (default 300, must be positive).

`.env.example` carries placeholders only (`LLM_MODEL=<model-id>`, `LLM_BASE_URL=https://<llm-endpoint>`). **Why this design:** the model id and endpoint are deployment configuration, not repository content. Decision U-2 forbids naming models, vendors or coding tools anywhere in code, docs, responses or commits, so the concrete model id lives only in the owner's `.env`; the provider is configurable so anyone can point extraction at their own compatible endpoint without changing code, and the repository never depends on one vendor. Recorded response bodies keep only `content`, `finish_reason`, `prompt_tokens` and `completion_tokens` — never the model name, response headers or key — so the evaluation and offline build replay identically without an endpoint or a key, and the scores describe the shipped extractor version and recordings rather than a named model. The request key deliberately excludes the model id: changing the configured model reuses an existing cached response for the same text and extractor version; use a separate `--data` cache root to record a different model.

### Request key and raw cache

The request key is `<accession>__<request-sha12>`, where the 12 lowercase hex characters are the start of the SHA-256 of the canonical request JSON (sorted keys) covering the messages, `temperature` and `extractor_version`, and **not** the model id. Responses are stored in the `llm` raw-cache endpoint at `raw/llm/<cik10>/<accession>__<request-sha12>/<fetched_at>.json.zst` (plain `.json` in fixtures) with ordinary manifest rows and `verify` coverage. The `llm` endpoint is additive: a cache without it still builds, and `raw.guidance` is empty if there are no responses and no regex rows.

### Modes and failure behaviour

- `recorded` (the default) reads the latest cached body for the key and raises `MissingRecordingError` naming the key when absent; it never makes a network call.
- `record` and `live` POST `{LLM_BASE_URL}/chat/completions` with the bearer key, JSON response format, model, messages, `temperature=0`, `max_tokens` and the configured timeout. A cached response is reused in every mode, so a request is never paid for twice.
- Requests pass through the repository limiter at **at most 1 request per second**. `tenacity` retries 5xx and transport timeouts; HTTP 429 gets one short retry with a wait capped at 5 seconds and then raises `LLMAllowanceExhaustedError`; other 4xx responses fail fast.
- A response whose `finish_reason` is not `stop` is never stored or reused and raises `LLMProviderError`. `extract-guidance --mode record/live` stops at an `LLMAllowanceExhaustedError` with the counts so far and leaves every prior response in the cache for a rerun; other per-document failures are counted and processing continues.
- Missing live settings raise `LLMProviderError` naming the missing variable and never its value. A non-JSON body or an empty choice raises `LLMProviderError`.

The session of 2026-12-27 recorded the reference-set responses (issue #171, PR #175): 231 API requests in total = 222 stored recordings (2 `prompt-v2` dev, 48 `prompt-v3` dev, 48 `prompt-v4` dev, 112 `prompt-v4` test and 12 fixture-issuer documents) + 8 rejected empty/truncated responses that were re-requested + 1 diagnostic request. The 222 stored recordings contain 1,469,929 prompt + 884,316 completion = 2,354,245 tokens. The committed `tests/fixtures/guidance/raw/` cache holds 256 recordings (4 dev `prompt-v2`, 48 dev `prompt-v3`, 48 dev `prompt-v4`, 112 test `prompt-v4`): 1,615,744 prompt + 1,068,225 completion = 2,683,969 tokens; the 112 test recordings alone hold 745,254 prompt + 484,952 completion = 1,230,206 tokens. The 12 fixture-issuer recordings under `tests/fixtures/sec/raw/llm/` add 75,755 + 19,295 = 95,050 tokens. Rejected/truncated attempts consumed tokens that are not stored or counted. The exact breakdown and the dev history are in [`docs/epic-09-evaluation.md`](epic-09-evaluation.md).

## Prompt and evidence guard (decision A-47; issue #160, PR #163)

`edgarpit/guidance/llm_extract.py` implements the versioned prompt, strict parsing, normalisation and the evidence guard. `PROMPT_VERSION = "prompt-v4"`; `edgarpit/guidance/prompts/` keeps `prompt-v1.md`, `prompt-v2.md`, `prompt-v3.md` and `prompt-v4.md`. A prompt file carries the instructions and JSON output schema for A-45 items with short worked examples written from scratch and no model or vendor names.

- **Message selection:** `build_messages(text)` returns the system message (instructions/schema) plus one user message with the cleaned text, guidance-bearing sentences first (outlook/guidance/expects/anticipates/forecast/range wording with a number) and the remaining sentences after, capped at `TEXT_CHAR_BUDGET = 16000` characters (about 4 000 input tokens). The extractor requests `MAX_OUTPUT_TOKENS = 65536` output tokens; the 65,536 cap was raised from 32,768 during the live run after five long releases hit the lower cap before emitting JSON (their endpoint spent part of the output budget on internal reasoning).
- **`parse_response(content, text, ctx)`:** accepts strict JSON (or a JSON object in a Markdown code fence) with a top-level `items` array, validates every item against the A-45 schema, normalises amounts, units, periods and metrics through `edgarpit/guidance/normalize.py`, and drops malformed or schema-failing items, counting `dropped_invalid`. **Evidence guard:** every item's `evidence` must be 1-500 characters and a substring of the cleaned `text` ignoring whitespace differences; the guard replaces matched evidence with the original text span (always a literal substring of the cleaned text) and drops any item whose evidence is not found, counting `dropped_no_evidence`. Kept items are numbered `1..n` in document order as `item_no`. It returns a Polars frame valid under `GuidanceSchema` with `source="llm"` and `extractor_version=PROMPT_VERSION`, plus `ExtractStats(items, dropped_no_evidence, dropped_invalid)`. `DocContext` carries `cik`, `accession`, `document`, `acceptance_ts`, `ts_imputed`, `fiscal_year_end_month` and `document_date`.
- **`extract_llm(text, ctx, provider)`:** makes exactly one provider call per document (`build_messages` → `provider.complete(..., max_tokens=MAX_OUTPUT_TOKENS, extractor_version=PROMPT_VERSION)` → `parse_response`); provider errors propagate.
- **Tuning (issue #171, PR #175):** four prompt versions were allowed by decision A-49 and all four were used: `prompt-v1` dev F1 0.748 (P 0.824, R 0.685), `prompt-v2` F1 0.806 (P 0.764, R 0.854), `prompt-v3` F1 0.896 (P 0.898, R 0.893), `prompt-v4` F1 0.940 (P 0.954, R 0.927, guidance-presence agreement 1.000) on the 48-document dev split (agreement with the reference labels, not accuracy). Tuning stopped at the cap; `prompt-v4` is the shipped version. The `prompt-v2` dev recordings no longer replay under the 16,000-character selection budget, and the `prompt-v1` recordings were removed, so only the current version is meant for replay.

## Normaliser (decision A-47; issue #153, PR #156)

`edgarpit/guidance/normalize.py` is shared by the LLM extractor and the regex baseline so both produce the same units, periods and metrics:

- `normalize_amount(value, scale, unit_hint) -> (amount, unit, currency)` turns a written number and scale word into whole units (thousands/millions/billions, `k`/`M`/`B`/`bn`/`mm`, commas, unicode minus and parentheses as negative). Per-share values keep `USD/shares` or `CAD/shares`; percentages become percent points (`42.5` for 42.5 %) with unit `percent` and currency null; currency comes from `$`/`US$`/`C$`/`CAD`/`USD` or the hint. An unknown scale or unit, or an ambiguous/mismatched currency, raises `ValueError`.
- `parse_period(text, *, fiscal_year_end_month, document_date) -> PeriodRef | None` parses fiscal-year, quarter and relative wording in the issuer's fiscal calendar. A fiscal year is the calendar year in which the issuer's fiscal year ends (Apple's October-December 2025 quarter is Q1 fiscal 2026); Q1 is the first quarter of that fiscal year; `next quarter` is resolved from `document_date` and the issuer's fiscal year-end month; the second half returns `None` because half-year guidance is outside the A-45 shape; an invalid month raises `ValueError`.
- `normalize_metric(label) -> (metric, basis)` maps the document's own label to the A-45 metric enum and basis through a documented synonym table (net sales/revenues/total revenue → `revenue`; adjusted or non-GAAP EPS → `eps_adjusted`/`non_gaap`; diluted or GAAP EPS → `eps_diluted`/`gaap`; gross margin, operating margin, operating income, net income, adjusted EBITDA, capital expenditures and free cash flow to their enum values; unknown labels → `other`/`unspecified`). Matching ignores case, punctuation and filler words, and an explicit basis marker overrides the default.

## Regex baseline (decision A-47; issues #158/#162, #172/#174)

`edgarpit/guidance/regex_extract.py` is the deterministic baseline over the same cleaned text and normaliser. `REGEX_VERSION = "regex-v4"`. `extract_regex(text, ctx)` makes no network or provider calls and returns a frame valid under `GuidanceSchema` with `source="regex"` and `item_no` in document order. It recognises prose expectation shapes (an expectation verb plus metric and amount/range, `<metric> guidance of`, expected growth of a percentage, passive "is expected to be"), tab-separated table rows while an `Outlook`/`Guidance` heading is active, qualifiers (`approximately`, `at least`, `up to`, `range`) and open ends, and basis context across a sentence or row. False-positive guards skip analyst/consensus references and reported historical results. Evidence is the matched sentence or tab line, verbatim, capped at 500 characters. The baseline was tuned on the dev split only (issue #172, PR #174); its `regex-v4` dev F1 is 0.632 (P 0.742, R 0.551) and its final test F1 is 0.410 (P 0.492, R 0.351) — agreement with the reference labels, not accuracy. It has no reconciliation-table reader and misses many table documents by design.

## Storage, build and QA (decisions A-37, A-45, A-50; issues #165/#166, #169/#173)

- **`build`:** `load.build_from_raw` calls `_ingest_guidance(raw, filings_text, filings)`. It gives every `EX-99.1` document in `filings_text` the issuer's fiscal year-end month (modal `report_date` month over annual filings, December when absent) and the acceptance date in `America/New_York` as its `DocContext`. The regex baseline runs over every document; for the LLM source it computes the request key for the current `PROMPT_VERSION` over the same text and replays a cached response only when the key matches (responses recorded for another prompt version or another text are ignored). Rows from both sources are concatenated and sorted by `(cik, accession, document, source, item_no)`. When `filings_text` has no `EX-99.1` documents or neither source produces rows, an empty contract frame is loaded; malformed cached responses and provider errors propagate. The offline fixture build derives `raw.guidance` 19 rows (11 LLM + 8 regex) and `main.guidance_pit` 19 rows.
- **Read surface (decision A-50):**
  - **Python:** `query.guidance(identifier, asof_ts, *, metric=None, source="llm", db=None)` returns the latest row per `(metric, period_type, fiscal_year, fiscal_quarter)` with `acceptance_ts <= asof_ts` (ties broken by ascending `accession` then `item_no`), ordered by the key tuple. `identifier` is a case-insensitive ticker or CIK; `asof_ts` must be timezone-aware; `metric` filters to one A-45 metric (unknown returns empty); `source` is `llm` or `regex`. `GuidanceResult` carries every `main.guidance_pit` column. Errors: `LookupError` for unknown/ambiguous issuer, `ValueError` for bad source or timestamp, `MissingTableError` when `main.guidance_pit` is absent.
  - **REST:** `GET /guidance` takes `asof` (required, aware ISO-8601), exactly one of `ticker` or `cik`, optional `metric`, and `source` (`llm` default or `regex`). It returns a list of `GuidanceResponse` objects mirroring the fields (UTC timestamps with `Z`). An issuer with no matching guidance returns `[]`; unknown issuers answer 404; bad/naive timestamps or missing/duplicate identifiers answer 422; a database without `main.guidance_pit` answers 501 naming the model.
  - **Explorer:** the "Guidance" panel appears only when `main.guidance_pit` exists. It has a source selector (`all`, `llm`, `regex`), shows the latest items known at the chosen as-of in a table and as cards with bounds, unit, qualifier, evidence and a filing-index link, and hides the panel on databases without the table so v1.x/v2 databases render as before.
  - **CLI:** `edgarpit guidance --db DB (--ticker T | --cik C) --asof TS [--metric M] [--source llm|regex] [--json]` prints the same rows as text or a JSON array.
- **Export (decision A-50/A-51):** `export` writes `guidance.parquet` when `main.guidance_pit` exists (a Phase 3 database therefore has nine Parquet files), and `explorer.duckdb` materialises the `main` tables (`fundamentals_pit`, `fundamentals_pit_usd`, `ratios_pit`, `events_8k`, `filings`, `filings_text`, `universe`, `guidance_pit`) with no raw tables or views; optional tables are omitted when their source is absent. The manifest records `explorer_database` with file name, bytes, SHA-256 and table list. A v1.0.0 database exports five Parquet files, a Phase 2 database eight, a Phase 3 database nine; export remains byte-deterministic for a fixed database.
- **QA:** the guidance section reports items grouped by `(source, metric, fiscal_year)`, evidence not found in the cleaned document text (must be zero), `low > high` violations (must be zero; a key violation that makes `qa` exit 1) and unit/metric inconsistencies (reported as a count and list; metric/unit family checks: EPS metrics must use per-share units, margin metrics percent, level metrics USD/CAD). A database without `main.guidance_pit` renders the section as `not built`. On the offline fixture build: 19 guidance rows, 0 evidence-missing, 0 `low > high`, 5 unit/metric inconsistencies (the fixture's `revenue` percent-growth guidance is flagged because the QA rule expects level units for `revenue`).

## The live run (issue #179, PR #180)

The full-universe run is recorded in [`reports/guidance-live-run.json`](../reports/guidance-live-run.json) (`prompt-v4`, `regex-v4`; selection `since=2022-01-01`, `limit=3000`, `mode=live`). It ran on the 250-issuer universe after the reference-set recordings.

### Coverage and counts

- Universe: **250 issuers**. Item 2.02 filings since 2022: **3,147** from **156** issuers.
- Eligible `EX-99.1` documents: **6,605** all years, **2,842** accepted since 2022-01-01. All **2,842** fit under the 3,000-request cap; coverage of eligible since-2022 documents is **100 %** (`selected_documents=2842`, `documents_with_llm_output=2842`, `documents_missing_llm_output=0`, `documents_llm_parse_failures=0`).
- LLM documents with items: **1,952**; documents with zero LLM items: **890**; LLM parse failures: **0**.
- LLM extraction: **2,847 requests** (448 initial sequential pass + 2,394 parallel-resume HTTP requests + 5 truncation retries + 0 on the second run). A second run over the same cache processed 2,842 documents with **0 requests** and 2,842 cached.
- LLM rows kept: **11,739** (`items_in_db=11739`, failures 0); **288 dropped** — **129** with no evidence substring (`dropped_no_evidence`) and **159** invalid/schema failures (`dropped_invalid`).
- Regex dry run (`extract-guidance --source regex` over the 2,842 selected since-2022 documents): 2,842 documents, **0 requests**, **9,101 items**, 0 dropped, 0 failures.
- Database totals (`main.guidance_pit`): **31,131 rows** = **11,739 LLM** + **19,392 regex**. The build's regex baseline covers every `EX-99.1` in `filings_text` (all 6,605 eligible documents across all years), not only the 2,842 selected since 2022, which is why the database has 19,392 regex rows while the CLI dry run over the selected set reported 9,101.

### Tokens, timing and sizes

- LLM tokens over the 2,842 stored responses: **19,451,201 prompt + 12,753,791 completion = 32,204,992**, average 11,331.8 per document (five rejected 32,768-token truncated attempts are excluded).
- Five truncation retries (`finish_reason=length` at `MAX_OUTPUT_TOKENS=32768`): AMT `0001053507-22-000065`, RCL `0000884887-23-000040`, GILD `0000882095-24-000025`, WM `0001104659-25-007338`, UNH `0000731766-26-000025`; after raising the cap to 65,536 all five completed with `finish_reason=stop` in 5 requests.
- Failures/fixes: `http_429=0`, `http_5xx_or_timeouts=0`, `truncated_responses=5`, `parse_or_schema_failures=0`, `second_attempt_successes=5`.
- Timings (seconds): incremental fetch 311; initial build 1,685; fetch-text Item 2.02 1,267; build after fetch-text 2,281; LLM live initial sequential pass 10,301; parallel resume 4,381; completion after cap fix 896; second run 86; regex dry run 265; live build 1,032; QA 8; export 10.
- Sizes (bytes): shared data cache 565,050,404 (manifest 36,547,382, 93,936 rows); LLM cache 1,294,882 (2,842 files); database 811,347,968; release 208,381,152 (11 files); QA report 1,155,095.
- QA: exit code **0**; `evidence_missing_count=0`; `low_high_violations=0`; the report line `Unit/metric inconsistencies (must be zero): 1598` records 1,598 unit/metric inconsistencies from percent growth guidance mapped to level metrics — see "Known limits".

### Rows by source, metric and year

The live database holds 11,739 LLM rows and 19,392 regex rows. LLM rows by metric: `other` 5,361, `revenue` 1,813, `eps_adjusted` 1,426, `eps_diluted` 811, `operating_margin` 489, `capex` 414, `ebitda_adjusted` 380, `free_cash_flow` 314, `gross_margin` 307, `operating_income` 238 and `net_income` 186. Regex rows by metric: `other` 9,767, `revenue` 2,651, `eps_adjusted` 2,039, `eps_diluted` 1,876, `operating_margin` 679, `free_cash_flow` 500, `gross_margin` 446, `capex` 383, `ebitda_adjusted` 368, `net_income` 360 and `operating_income` 323. LLM fiscal years span 2021–2036 (2,610 in 2026, 2,406 in 2025, 2,123 in 2023); regex fiscal years include implausible early years (1928, 1987, 1995, 2011–2013) from noisy table/prose matches, reported by QA rather than hidden.

## Key decisions and issue/PR map

- **A-45 guidance record** (issue #145, PR #150): one row per extracted item, known at `acceptance_ts`; whole units, percent points, fiscal calendar by end year; unique `(accession, document, source, item_no)`.
- **A-46 LLM provider** (issue #154, PR #155; provider hardening in issue #171, PR #175): Chat-Completions-compatible client, recorded/record/live modes, `llm` raw cache, request key without the model id, stored body without model name, 1 req/s limiter, non-stop responses never reused, persistent 429 stops the run; `LLM_TIMEOUT_SECONDS` configurable (default 300).
- **A-47 extraction** (issues #153/#156, #158/#162, #160/#163, #172/#174, #171/#175): shared normaliser, regex baseline with `regex-v4`, versioned prompt `prompt-v4`, strict parse and evidence guard, `MAX_OUTPUT_TOKENS=65536`.
- **A-48 reference set** (issues #146/#149, #159/#164, #167/#170): deterministic 160-document sample (seed `20261221`), 48 dev / 112 test split by issuer, `docs/` cleaned texts, `gold.jsonl` reference labels, labelling CLI and guide.
- **A-49 evaluation** (issues #152/#157, #181/#182): one-to-one matching, per-field exact match, bootstrap intervals, split discipline, final test report and drift guard; see [`docs/epic-09-evaluation.md`](epic-09-evaluation.md).
- **A-50 read surface and release** (issues #165/#166, #169/#173, #148/#161): `main.guidance_pit`, `query.guidance`, `GET /guidance`, explorer panel, `guidance.parquet`, `explorer.duckdb`, QA checks; full-universe live run since 2022-01-01 capped at 3,000 requests.
- **A-52 negative cache** (issue #147, PR #151): 404 manifest absent rows, `known missing` counts and `--recheck-absent` — a Phase 3-era raw-cache contract change recorded in `docs/architecture.md` §5.
- **U-3 reference labels, disclosed** (2026-12-21): the labels are a reference set produced by an LLM annotator (a different model from the extractor under evaluation) and not reviewed by a person; every score is agreement with the reference labels, never accuracy against human judgement; agreement between two models can share the same blind spots; the deviation from PRD FR-3.2's "hand-labeled" requirement is recorded in [`docs/epic-09-evaluation.md`](epic-09-evaluation.md) and [`docs/release-notes-v2.0.0.md`](release-notes-v2.0.0.md).
- **Why split by issuer and deterministic seed:** issuers share house style and documents are not independent; keeping an issuer wholly in dev or test prevents tuning leakage, and the committed seed makes the sample reproducible.
- **Why replay recorded responses:** the final evaluation and offline build must be reproducible without an endpoint or key and must not change when a provider changes; the recordings are the frozen evidence.

## Deviations from the plan

- **PRD FR-3.2 "hand-labeled" is not met.** The 160 labels were produced by an LLM annotator and not reviewed by a person (U-3). The repository calls them the reference set and reports agreement with those labels, not accuracy against human judgement; the deviation is recorded here, in the evaluation document and in the release notes. No vendor or model names appear.
- **The model is configuration, not repository content.** The concrete model id lives only in the owner's `.env`; `.env.example` has a placeholder, stored responses omit the model name and the request key excludes it (U-2, A-46).
- **Prompt budget and output cap changed during tuning and the live run.** The text selection budget moved to 16,000 characters, which changed request keys: `prompt-v1` recordings were removed and `prompt-v2` dev recordings no longer replay under the current version; `prompt-v3` and `prompt-v4` dev recordings and all `prompt-v4` test recordings replay. `MAX_OUTPUT_TOKENS` was raised from 32,768 to 65,536 after five long live responses hit the lower cap.
- **The build's regex baseline runs over every `EX-99.1` in `main.filings_text`**, while `extract-guidance` selects Item 2.02 filings from the database and the `fetch-text --items 2.02` command is what limits the live cache to Item 2.02 press releases. This is why the live database holds 19,392 regex rows (all 6,605 eligible documents) against 9,101 in the since-2022 dry run.
- **`guidance.parquet` and `explorer.duckdb`** follow the existing export versioning: a Phase 3 database has nine Parquet files and an explorer database; a Phase 2 database also gets `explorer.duckdb` because decision A-51 precedes Phase 3 storage; a v1.0.0 database still exports the same five files.
- **The QA unit/metric rule reports growth-percent rows.** Percent growth guidance mapped to `revenue` or an EPS metric (for example "revenue to grow at a mid-twenties percentage rate") is counted as a unit/metric inconsistency even though the unit follows the wording; QA reports 5 such rows in the fixture build and 1,598 in the live build and exits 0 because they are not key violations.

## Known limitations and deferred items

- **Reference labels are not human-reviewed.** The 160 labels in `tests/fixtures/guidance/gold.jsonl` are a reference set produced by an LLM annotator and not reviewed by a person (U-3). Every score is agreement with those labels, not accuracy; agreement between two models can share the same blind spots, and 92 of 160 documents carry an annotator note recording an ambiguity. A human audit is future work. On the final 112-document test split, `prompt-v4` agrees at F1 0.851 (P 0.829, R 0.875, 95 % CI 0.798–0.900) and `regex-v4` at F1 0.410 (P 0.492, R 0.351, 0.333–0.484); dev scores (0.940 and 0.632) are tuning numbers, not held-out results.
- **Evaluation weaknesses:** strict item key, exact `metric_text`/`evidence` equality and greedy evidence-overlap matching penalise some otherwise correct items; per-field rates condition on matched pairs and have no intervals; the sample is 160 documents from 110 large-universe issuers over 2014–2026, not a random sample of all filers; the reference set is small enough that one document moves a score.
- **Scope is Item 2.02 press releases only.** Other exhibits, the primary 8-K document, other 8-K items and filings outside the 250-issuer universe are not extracted. The live run covers Item 2.02 press releases accepted 2022-01-01 or later; 890 of 2,842 selected documents produced zero LLM items and 288 LLM items were dropped (129 no-evidence, 159 invalid).
- **Known limits of the live guidance table (checked on the live export).** LLM rows cover **130 of the 250 issuers** and only releases accepted since **2022-01-01** (earliest 2022-01-11); regex rows cover **136 issuers** and releases since **2014-06** (earliest 2014-06-12). **179 regex rows** carry a fiscal year more than one year before the filing year (as early as **1928**), so filter regex rows by year. **Growth guidance is stored under `revenue`/`eps_*` with `unit = 'percent'`** (live export: 932 `revenue`, 165 `eps_diluted` and 246 `eps_adjusted` rows, 1,343 total), so always filter on `unit`. At least one LLM row is mis-typed: BLCO `0001860742-23-000012` (`ex991q1-2023.htm`) stores "Adjusted EBITDA (non-GAAP)" of $700–$750 million as `metric = 'eps_adjusted'` with `unit = 'USD/shares'`; guard `eps_adjusted` queries for this case. Neither extractor or its version was changed for this note.
- **The provider is one configured endpoint and one run.** No model name is stored, so the recorded numbers describe the shipped `prompt-v4` recordings, not a named model or LLM extraction in general; there is one response per document at temperature 0 and no sampling variance. A cached response is keyed without the model id, so a changed model reuses existing recordings unless a separate cache root is used. `prompt-v1`/`prompt-v2` dev recordings are removed or stale.
- **Regex baseline is a lower bound.** `regex-v4` has no reconciliation-table reader and misreads side-by-side columns, scales and comparison years in places; its 0.410 test F1 is agreement with the reference labels, not a ceiling for pattern extraction.
- **QA reports rather than fails on unit/metric inconsistencies.** The fixture build has 5 and the live build 1,598 such rows (mostly percent growth guidance mapped to level metrics); evidence-missing and `low > high` are zero. A metric/unit model for growth percentages would need a contract revision.
- **Live-run cost and scale:** 2,847 requests and 32.2 M tokens for 2,842 documents; the database grew to 811 MB and the release to 208 MB (11 files); the initial sequential pass and builds took hours (timings above). The `llm` cache holds 2,842 plain JSON files (1.29 MB reported in the run record).
- **The API and explorer remain single-process development services** with no authentication, pagination or rate limiting; run them locally or behind a gateway. Guidance pages and exports are only as fresh as the last build.
