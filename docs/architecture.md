# edgar-pit — architecture


## 1. Purpose and the one rule

edgar-pit builds a point-in-time (PIT) fundamentals and corporate-events dataset from SEC EDGAR. The single correctness rule is:

> A value is known at time `t` if and only if the filing that carried it has `acceptance_ts <= t`.

`period_end`, `filed`, `filing_date`, `fy` and `fp` never decide what was known. Every query, model and test is built around that rule.

## 2. Data flow

```
config/universe.csv, config/universe_large.csv
      │
      ▼
SecClient (rate-limited, retrying, User-Agent)  ──►  raw cache (immutable, zstd, SHA-256 manifest)
  submissions + paginated pages                          │
  companyfacts, companyconcept, frames                   │
  per-filing SGML headers (acceptance time)              │
  filing index + 8-K documents                           │
  company_tickers                                        │
ValetClient (same limiter) ──► Bank of Canada FX series  │
                                                         ▼
ingest/submissions.py   ─► filings, events_8k  ┐
ingest/headers.py       ─► acceptance times    │
ingest/companyfacts.py  ─► facts_raw           ├─► load.py (Pandera-validated) ─► DuckDB schema `raw`
text/fetch.py           ─► index + docs         │
text/ingest.py          ─► filings_text        │                                    │
fx/valet.py             ─► fx_daily            │                                    ▼
guidance/llm_extract.py + regex_extract.py ─► guidance                           │
  (through normalize.py)                                                           │
LLM provider (recorded / record / live) ──► llm responses in the raw cache        │
                                                     dbt (transform/): stg → int → fundamentals_pit,
                                                     fundamentals_pit_usd, ratios_pit, events_8k,
                                                     filings, filings_text, guidance_pit
                                                                                       │
              query.py (asof/history/events/filing_text/guidance) ◄────────────────────┘
                      │            │             │
                  Python API    FastAPI       Streamlit explorer
                                                                                       │
                          export.py ─► Parquet + manifest.json + explorer.duckdb (GitHub Release)
```

`fetch`, `fetch-text`, `fx` and `extract-guidance` in `record`/`live` mode only
write to the raw cache; `build` only reads it, so the database remains a pure
function of the cache (decisions A-37, A-46).

## 3. Modules

| Module | Responsibility |
|---|---|
| `edgarpit/config.py` | Settings from env (`SEC_USER_AGENT`, rate limit, paths, `EDGARPIT_DB`); pydantic-settings; `.env` support. |
| `edgarpit/sec_client.py` | `SecClient`: `get_json(url)`, `get_text(url)`; token bucket ≤5 req/s; tenacity retries; raw cache writer + manifest; offline mode reading a cache/fixtures dir; URL builders for submissions, companyfacts, companyconcept, frames, headers, filing indexes, documents, tickers. |
| `edgarpit/rawcache.py` | Raw cache layout, exclusive-create writes, manifest append with absent 404 rows (`CacheStatus`, `latest_status`, `write_absent`), "latest per key" reader (compressed or plain); `python -m edgarpit.rawcache verify DIR`. |
| `edgarpit/universe.py` | Load/validate `config/universe.csv` (and the large universe); `resolve` against `company_tickers.json`. |
| `tools/build_universe_large.py` | Build `config/universe_large.csv` from SEC frames, companyconcept and submissions (decision A-36); see section 5. |
| `edgarpit/schemas.py` | Pandera (Polars) schemas for `filings`, `facts_raw`, `events_8k` (staging), `filings_text`/`fx_daily` (Phase 2 raw) and `guidance` (Phase 3 raw, `GuidanceSchema` with `GUIDANCE_COLUMNS`/`GUIDANCE_DUCKDB_TYPES`, decision A-45); the column lists are the staging contract. |
| `edgarpit/concepts.py` | Load `config/concept_map.yaml`; map `(taxonomy, concept)` → canonical field with rank. |
| `edgarpit/ingest/submissions.py` | Submissions JSON (+ pages) → `filings`, `events_8k` DataFrames. |
| `edgarpit/ingest/headers.py` | Parse `.hdr.sgml` → acceptance time (America/New_York → UTC), form, items, filing date. |
| `edgarpit/ingest/companyfacts.py` | Companyfacts JSON → `facts_raw` long DataFrame. |
| `edgarpit/text/discover.py` | Filing `-index-headers.html` → the primary 8-K/8-K/A document and every `EX-99.1` (decision A-30). |
| `edgarpit/text/clean.py` | EDGAR HTML → plain text (decision A-31). |
| `edgarpit/text/segment.py` | Plain text + the filing's item codes → item sections, or one `unsegmented` section (decision A-31). |
| `edgarpit/text/fetch.py` | `fetch-text` orchestration: select the 8-Ks carrying the requested items from a built database and cache their index page and documents (decisions A-30, A-37, A-40), skipping keys whose latest manifest row is absent unless `recheck_absent=True`; never writes `raw.filings_text`. |
| `edgarpit/text/ingest.py` | Cached filing index and documents → `raw.filings_text`. |
| `edgarpit/fx/valet.py` | Bank of Canada Valet client (same limiter, retries and cache), `fetch_fx` (fetch the series into the cache only when it changed), and `parse_valet` → `raw.fx_daily` (decisions A-32, A-37). |
| `edgarpit/llm/provider.py` | `LLMProvider`, `Message`, `LLMResponse`, `request_key`, `LLMProviderError`, `LLMAllowanceExhaustedError`, `MissingRecordingError`: Chat Completions-compatible client with `recorded`/`record`/`live` modes over the `llm` raw-cache endpoint (decision A-46). |
| `edgarpit/guidance/normalize.py` | `normalize_amount`, `parse_period`, `normalize_metric`, `PeriodRef`: shared amount/unit, fiscal-period and metric normaliser (decision A-47). |
| `edgarpit/guidance/llm_extract.py` | `PROMPT_VERSION`, `DocContext`, `ExtractStats`, `build_messages`, `parse_response`, `extract_llm`: versioned prompt, strict parse and evidence guard (decision A-47). |
| `edgarpit/guidance/regex_extract.py` | `REGEX_VERSION`, `extract_regex`: deterministic regex baseline over the same text and normaliser (decision A-47). |
| `edgarpit/guidance/evaluate.py` | `GoldItem`, `GoldDoc`, `EvalReport`, `load_gold`, `match_items`, `score`: reference-set loading, matching and evaluation metrics (decisions A-48, A-49, U-3). |
| `edgarpit/guidance/label.py` | `run_labeller`, `check_gold`: body of `edgarpit label` and `--check` (decision A-48). |
| `edgarpit/guidance/run.py` | `ExtractRunReport`, `extract_guidance`: body of `edgarpit extract-guidance` (decisions A-46, A-50). |
| `edgarpit/guidance/cli_query.py` | `run_guidance_query`: body of `edgarpit guidance` (decision A-50). |
| `edgarpit/guidance/cli_eval.py` | `run_eval`: body of `edgarpit eval-guidance` (decision A-49). |
| `edgarpit/load.py` | Validate DataFrames and load into `raw.*`; `build_from_raw(raw_dir, out_dir)` runs ingest (including cached text, FX and guidance derived from cached LLM responses and the regex baseline) → load → dbt. |
| `edgarpit/devdb.py` | Foundation helper: create `raw.*` tables from `tests/fixtures/staging/*.csv` (or empty) for dbt/query work before ingest exists. |
| `edgarpit/ratios.py` | Python ratio rule (same-currency/unit guard) used by tests and query. |
| `edgarpit/query.py` | `asof()`, `history()`, `events()`, `filing_text()`, `issuers()`, `fields()` and Phase 3 `guidance()` over DuckDB. |
| `edgarpit/qa.py` | Coverage, restatements, imputed timestamps, unmapped concepts, unit/currency anomalies, header-vs-API disagreements, Phase 2 coverage (text rows, FX conversions and unconverted reasons) and Phase 3 guidance coverage (counts, evidence substrings, `low > high`, unit/metric consistency); non-zero exit on key violations, including guidance `low > high`. |
| `edgarpit/export.py` | Deterministic Parquet + `manifest.json` + slim `explorer.duckdb`; the Phase 2 and Phase 3 tables ship when the database has them (section 9). |
| `edgarpit/fetch.py` | Fetch orchestration for a universe (submissions, paginated pages, companyfacts, SGML headers); `incremental` skips unchanged issuers (decision A-34); `fetch_universe_rechecking_absent` re-requests known-404 keys for `--recheck-absent`. |
| `edgarpit/cli.py` | Typer app `edgarpit`: `universe resolve`, `fetch`, `fetch-text`, `build`, `fx`, `asof`, `qa`, `export` (section 12), and `label`, `extract-guidance`, `eval-guidance`, `guidance` (section 18). |
| `transform/` | dbt-duckdb project, including the `guidance_pit` model and its singular tests (section 13). |
| `api/main.py` | FastAPI over `query.py`: `/asof`, `/history`, `/events`, `/text`, `/guidance`, `/health`. |
| `explorer/app.py` | Streamlit + Altair over `query.py`, including the conditional Guidance panel (section 17). |

## 4. Acceptance time (why the SGML header)

The submissions API's `acceptanceDateTime` is currently unreliable: as of October 2026 it is shifted by the New York UTC offset for many filings, in a direction that varies by issuer and day (verified: Apple's 2026-07-30 8-K, accepted 16:30:28 ET, is reported as `2026-07-31T00:30:28Z`). An early timestamp is lookahead, so the API value cannot be the source of truth.

- `acceptance_ts` comes from `<ACCEPTANCE-DATETIME>YYYYMMDDHHMMSS` in `https://www.sec.gov/Archives/edgar/data/<cik-int>/<accession-no-dashes>/<accession>.hdr.sgml`, interpreted in `America/New_York` (DST-aware via `zoneinfo`) and converted to UTC.
- Headers are fetched for every accession referenced by a `us-gaap`/`ifrs-full` fact and every 8-K/8-K/A, under the same rate limiter and User-Agent; they are immutable, so a cached header is never re-fetched.
- `acceptance_ts_api` keeps the API value for QA comparison only.
- Fallback when no header yields an acceptance time: `greatest(filing_date 23:59:59 America/New_York, acceptance_ts_api + 6 h)`, the API term only when present, with `acceptance_ts_source='filing_date_eod'` and `ts_imputed=true` (decision A-23). The six-hour margin covers the submissions API's observed four- to five-hour shift in either direction, so paper filings (which EDGAR may date a week before acceptance) are never timed before their true acceptance and cannot leak a value early.
- Pre-2001 headers carry no `<ACCEPTANCE-DATETIME>` (decision A-26): `parse_header` raises `MissingAcceptanceTime` only for that case, ingest uses the fallback above raised to at least `<DATE-OF-FILING-DATE-CHANGE>` 23:59:59 America/New_York when the header has one, and the header's `<ITEMS>` still feed the 8-K events. Any other malformed header fails the build.
- A cached header whose accession has no submissions row becomes a `raw.filings` row built from the header (`source='header'`, `acceptance_ts_source='sgml_header'`, decision A-24).

## 5. Raw cache

```
<dir>/raw/
  submissions/<cik10>/<fetched_at>.json.zst
  submissions_page/<cik10>/<page-stem>/<fetched_at>.json.zst
  companyfacts/<cik10>/<fetched_at>.json.zst
  headers/<cik10>/<accession>/<fetched_at>.hdr.sgml.zst
  company_tickers/_/<fetched_at>.json.zst
  filing_index/<cik10>/<accession>/<fetched_at>.html.zst
  documents/<cik10>/<accession>__<filename>/<fetched_at>.<ext>.zst
  fx/_/<series>/<fetched_at>.json.zst
  frames/_/<taxonomy>__<tag>__<unit>__<period>/<fetched_at>.json.zst
  companyconcept/<cik10>/<taxonomy>__<tag>/<fetched_at>.json.zst
  llm/<cik10>/<accession>__<request-sha12>/<fetched_at>.json
  manifest.jsonl
```

- `<fetched_at>` = `YYYYMMDDTHHMMSSffffffZ` (UTC, microseconds). Exclusive create; never overwrite; write to a temp file then rename.
- `manifest.jsonl` rows: `path`, `url`, `endpoint`, `cik`, `sha256` (uncompressed body), `bytes`, `http_status`, `fetched_at`.
- A known 404 is recorded in `manifest.jsonl` as an absent row: `url`, `endpoint`, `cik`, `key` (the cache key; `""` for a main document), `fetched_at`, `http_status` and `absent: true`, with no `path`, `sha256` or `bytes` because no body file is written. A key's newest entry is the row with the greatest `(fetched_at, manifest position)`; an absent latest row makes `latest()` return `None` (never an older body) and `latest_status()` return `absent` (distinct from `missing` when never fetched), while `verify` accepts absent rows without looking for a file. A later stored body supersedes an absence. `fetch` and `fetch-text` record 404s as absent rows and skip keys whose newest row is absent, counting them as `known missing` separately from `not found this run`, unless `--recheck-absent` is given.
- Readers take the latest `<fetched_at>` per key and accept `.zst` or plain files. Fixtures use the same layout uncompressed.
- `filing_index` keys are accessions: the page is `https://www.sec.gov/Archives/edgar/data/<cik-int>/<acc-no-dashes>/<accession>-index-headers.html`, which lists each document's SGML `<TYPE>` and `<FILENAME>` (`index.json` has no types).
- `documents` keys are `<accession>__<filename>` and the stored file keeps the document's own extension (`.htm`, `.html`, `.txt`), so a key names exactly one file and a reader never mistakes one document for another. A filing's documents are immutable, so they are fetched once and never re-fetched.
- `fx` keys are Bank of Canada Valet series ids (`FXUSDCAD`) in the global `_` slot, with `""` in the manifest's `cik`, like `company_tickers`. A series is stored whole, so the key does not depend on the date range requested.
- `frames` documents are global XBRL snapshots from `/api/xbrl/frames/<taxonomy>/<tag>/<unit>/<period>.json`, keyed `<taxonomy>__<tag>__<unit>__<period>` in the global `_` slot with `""` in the manifest's `cik`. A frame is one calendar period, so it is an immutable snapshot.
- `companyconcept` documents are one issuer's history of one tag from `/api/xbrl/companyconcept/CIK<cik10>/<taxonomy>/<tag>.json`, keyed `<taxonomy>__<tag>` under the issuer's CIK.
- `llm` keys are `<accession>__<request-sha12>` under the issuer's CIK and store one recorded provider response as `.json` (`.json.zst` in a live cache; plain in fixtures; decision A-46); the body holds only the response content, finish reason and token counts, never the model name, headers or key.
- The fixture cache at `tests/fixtures/sec/raw` carries the 8-K text, `FXUSDCAD` and 12 recorded `llm` responses for the fixture issuers and their manifest rows, so an offline build exercises text extraction, USD conversion and both guidance sources end to end (decisions A-44, A-47). `tests/fixtures/guidance/raw` is the separate recorded-response root for the evaluation set (`llm/**` and its manifest, 256 recordings); it is never part of the build cache. `tests/fixtures/fx` keeps `IEXE0101` as research evidence only; it is never ingested.
- All endpoints share the same rate limiter, User-Agent and retry policy (decisions A-2, A-3); the Bank of Canada requests go through the same client.

### Large universe (decisions A-33, A-36)

`config/universe_large.csv` is built by `tools/build_universe_large.py` from SEC
and Bank of Canada data only: the top ~125 US issuers by `dei:EntityPublicFloat`
and the top ~125 Canadian issuers by latest total assets in USD, with every
`config/universe.csv` issuer kept. A Canadian issuer is one whose submissions
business or mailing address carries a Canadian province code (`A0`–`A9`,
`B0`–`B2`, `Z4`) or a Canadian place name, found from a submissions sweep — a
frame `loc` never decides it. Total assets come from `companyconcept` `us-gaap:Assets` or
`ifrs-full:Assets`, converted at the latest `FXUSDCAD` observation for ranking
only. Funds and blank-check companies are excluded; an issuer needs an annual
report (10-K, 40-F or 20-F) within two years. The file is a static issuer list
for a fetch run: frames carry no acceptance time, so nothing in it decides what
was known when.

### Incremental fetch (decision A-34)

`data.sec.gov` sends no `ETag` or `Last-Modified`, so the only change signal is the document itself. An issuer is unchanged when the newly fetched submissions document's newest accession and filing count equal the cached one (`fetch.submissions_unchanged`); then its pages, companyfacts and headers are skipped and the run reports `skipped N unchanged`. One submissions request per issuer per run. A submissions document with a new accession, a different count or no cached predecessor is fetched in full, so the run is always safe to repeat.

## 6. Staging contract (`raw` schema, Pandera in `edgarpit/schemas.py`)

The six data tables are the staging contract: the five below plus `raw.guidance`
(section 13, decision A-45). `edgarpit/schemas.py` declares each one's
columns, order, dtypes and nullability in `SCHEMAS`, `COLUMNS` and
`DUCKDB_TYPES`, `load.load_tables` validates all six frames and writes them in
one transaction, and `tests/fixtures/staging/<table>.csv` mirrors them one CSV
per table (including `guidance.csv`). `build` creates `filings_text` and
`fx_daily` empty when the raw cache holds no `filing_index` or `fx` entries and
`raw.guidance` empty when there are no guidance sources, so a Phase 1 cache
still builds (decision A-37). `raw.concept_map` and `raw.universe` are the
reference tables loaded by `load.load_reference_tables`.

### `raw.filings` — one row per filing
| column | type | notes |
|---|---|---|
| cik | VARCHAR(10) | zero-padded |
| accession | VARCHAR | `NNNNNNNNNN-YY-NNNNNN`, unique |
| form | VARCHAR | e.g. `10-K`, `40-F`, `8-K/A` |
| filing_date | DATE | |
| report_date | DATE NULL | |
| acceptance_ts | TIMESTAMPTZ | authoritative, UTC |
| acceptance_ts_source | VARCHAR | `sgml_header` \| `filing_date_eod` |
| acceptance_ts_api | TIMESTAMPTZ NULL | diagnostic only |
| ts_imputed | BOOLEAN | `acceptance_ts_source <> 'sgml_header'` |
| primary_document | VARCHAR NULL | |
| items | VARCHAR NULL | raw comma-separated 8-K items |
| is_amendment | BOOLEAN | form ends with `/A` |
| is_xbrl | BOOLEAN | |
| source | VARCHAR | `recent`, a page file name, or `header` (a row built from a cached header, decision A-24) |

### `raw.events_8k` — one row per (8-K or 8-K/A, item)
| column | type |
|---|---|
| cik | VARCHAR(10) |
| accession | VARCHAR |
| form | VARCHAR |
| acceptance_ts | TIMESTAMPTZ |
| ts_imputed | BOOLEAN |
| item_code | VARCHAR (e.g. `2.02`) |
| item_label | VARCHAR (from `config/8k_items.yaml`; `unknown` if unmapped) |

Unique key: `(accession, item_code)`.

### `raw.facts_raw` — one row per companyfacts entry
| column | type | notes |
|---|---|---|
| cik | VARCHAR(10) | |
| taxonomy | VARCHAR | `us-gaap` \| `ifrs-full` \| `dei` |
| concept | VARCHAR | |
| unit | VARCHAR | as in companyfacts (`USD`, `CAD`, `shares`, `USD/shares`, `pure`) |
| value | DOUBLE | |
| period_start | DATE NULL | null for instants |
| period_end | DATE | |
| fy | INTEGER NULL | filing's fiscal year — never period identity |
| fp | VARCHAR NULL | filing's fiscal period — never period identity |
| form | VARCHAR | |
| accession | VARCHAR | |
| filed | DATE | |
| frame | VARCHAR NULL | |

`facts_raw` is pure companyfacts; `acceptance_ts` is attached in dbt by joining `raw.filings` on `accession`.

### `raw.filings_text` — one row per (document, section) of an 8-K (decision A-31)

| column | type | notes |
|---|---|---|
| cik | VARCHAR(10) | |
| accession | VARCHAR | |
| acceptance_ts | TIMESTAMPTZ | copied from `raw.filings`; the only thing that decides when the text is known |
| ts_imputed | BOOLEAN | copied from `raw.filings` |
| document | VARCHAR | EDGAR file name, e.g. `aapl-20260730.htm` |
| doc_type | VARCHAR | `primary` (the 8-K/8-K/A document) \| `EX-99.1` |
| section | VARCHAR | EDGAR item code (`2.02`) \| `unsegmented` |
| section_order | INTEGER | 1-based position in the document |
| text | VARCHAR | cleaned plain text |
| sha256 | VARCHAR | lowercase hex SHA-256 of `text` |
| char_count | INTEGER | character length of `text` |

Unique key: `(accession, document, section, section_order)`.

Text rule (decision A-31): the documents of a filing come from its
`-index-headers.html` page — the primary 8-K/8-K/A document and every `EX-99.1`
exhibit. Each is converted from HTML to text with BeautifulSoup and the lxml
parser: scripts, styles, `head` and hidden XBRL are removed, tables are flattened
to one tab-separated line per row, entities are resolved and whitespace is
normalised. The text is split on `Item N.NN` headings that match the filing's own
item list; when the headings do not cover the expected items exactly once and in
order, the whole document is a single `section='unsegmented'` row instead of a
guess; `EX-99.1` exhibits are never segmented, each one is a single
`unsegmented` row (decision A-40). `sha256` and `char_count` describe the stored
`text`, so a consumer can deduplicate and verify a section without re-reading
the document. Nothing in the
document (its dates, its period) decides what was known: the row carries the
filing's `acceptance_ts`.

### `raw.fx_daily` — one row per (series, rate date) (decision A-32)

| column | type | notes |
|---|---|---|
| series | VARCHAR | Valet series id; `FXUSDCAD` = Canadian dollars per US dollar |
| rate_date | DATE | observation date (a Bank of Canada business day) |
| value | DOUBLE | rate in the series' quotation; strictly positive |
| known_at | TIMESTAMPTZ | `rate_date` 17:00 `America/Toronto` in UTC |
| source | VARCHAR | `valet` |

Unique key: `(series, rate_date)`.

FX rule (decision A-32): the Bank of Canada Valet `FXUSDCAD` series is business
daily from 2017-01-03. The publication time is not in the response, so a rate for
date `d` is treated as known at `d` 17:00 `America/Toronto` (the Bank publishes
around 16:30 ET): never earlier than publication, so never lookahead.
Conversion uses the latest observation on or before the period end, and a
converted value's `asof_ts` is `greatest(acceptance_ts, fx_known_at)`. Only `CAD`
and `USD` currency units are converted; other currencies are excluded and counted
by QA. Period ends before the first observation are not converted and are counted
by QA too.

### `raw.concept_map` — one row per (field, taxonomy, concept) (decision A-20)

| column | type | notes |
|---|---|---|
| field | VARCHAR | canonical field from `config/concept_map.yaml` |
| taxonomy | VARCHAR | `us-gaap` \| `ifrs-full` |
| concept | VARCHAR | |
| concept_rank | INTEGER | 1-based position in the field's ordered list for that taxonomy |
| kind | VARCHAR | `duration` \| `instant` |
| unit_family | VARCHAR | `currency` \| `shares` \| `currency_per_share` |

Loaded by `edgarpit.load.load_reference_tables`; dbt maps concepts only through this table.

### `raw.universe` — one row per issuer (decision A-20)

| column | type | notes |
|---|---|---|
| ticker | VARCHAR | |
| cik | VARCHAR(10) | zero-padded |
| name | VARCHAR | |
| country | VARCHAR | |
| filer_type | VARCHAR | |

Loaded by `edgarpit.load.load_reference_tables` from `config/universe.csv` (or
`config/universe_large.csv` for a Phase 2 fetch); dbt attaches tickers only
through this table. One ticker per CIK is the contract: separately registered
subsidiaries (TC Energy and TransCanada PipeLines) stay separate rows (decision
A-44).

## 7. Column contract — dbt output models (schema `main`)

Frozen in Epic 0. The query layer depends only on these columns.

### `fundamentals_pit` — one row per (cik, field, period_start, period_end, accession)
| column | type | notes |
|---|---|---|
| cik | VARCHAR(10) | |
| ticker | VARCHAR NULL | from universe |
| field | VARCHAR | canonical field from `config/concept_map.yaml` |
| period_start | DATE NULL | null for instant fields |
| period_end | DATE | |
| period_type | VARCHAR | `FY` \| `Q` \| `OTHER` (decision A-6) |
| accession | VARCHAR | |
| form | VARCHAR | |
| acceptance_ts | TIMESTAMPTZ | |
| ts_imputed | BOOLEAN | |
| value | DOUBLE | |
| unit | VARCHAR | |
| currency | VARCHAR NULL | ISO code parsed from unit (`USD`, `CAD`, …); null for `shares`/`pure` |
| source_taxonomy | VARCHAR | |
| source_concept | VARCHAR | |
| concept_rank | INTEGER | position in the field's ordered concept list (1 = preferred) |
| version | INTEGER | 1..n by (acceptance_ts, accession) within (cik, field, period_start, period_end) |
| first_value | DOUBLE | value of version 1 |
| is_restatement | BOOLEAN | decision A-7 |
| pct_change_vs_first | DOUBLE NULL | |
| restatement_kind | VARCHAR | `none` \| `split_adjustment` \| `revision` (decision A-25); `split_adjustment` only for share-based unit families whose change is a near-integer split factor |

Concept selection: for each (cik, field, period, accession) keep the lowest `concept_rank` present in that accession.

### `fundamentals_pit_usd` — `fundamentals_pit` converted to USD (decision A-32)

Every column of `fundamentals_pit`, unchanged and in the same order, plus:

| column | type | notes |
|---|---|---|
| value_usd | DOUBLE NULL | `value` in USD; null when `converted` is false |
| fx_rate | DOUBLE NULL | `FXUSDCAD` observation used (Canadian dollars per US dollar); `1.0` for a USD value; null when unconverted |
| fx_rate_date | DATE NULL | observation date of `fx_rate`; null for a USD value and for an unconverted row |
| fx_known_at | TIMESTAMPTZ NULL | `fx_rate_date` 17:00 `America/Toronto` in UTC; null like `fx_rate_date` |
| converted | BOOLEAN | true when `value_usd` is populated |
| asof_ts | TIMESTAMPTZ | when the row is known: `greatest(acceptance_ts, fx_known_at)` for a converted CAD row and `acceptance_ts` for a USD or unconverted row |
| unconverted_reason | VARCHAR NULL | null when converted; `no_rate` when a CAD period ends before the first observation; `currency_out_of_scope` for any other currency, including rows with no currency (decision A-38) |

Key: the same `(cik, field, period_start, period_end, accession)` as
`fundamentals_pit`, so a converted row keeps the version identity of the row it
came from.

Conversion rule: a `USD` row needs no observation — `value_usd = value`,
`fx_rate = 1.0`, `fx_rate_date` and `fx_known_at` null, `asof_ts = acceptance_ts`.
A `CAD` row uses the latest `FXUSDCAD` observation on or before `period_end`:
`value_usd = value / fx_rate` and `asof_ts = greatest(acceptance_ts, fx_known_at)`.
A row whose currency is neither `USD` nor `CAD`, or whose `period_end` precedes
the first observation, keeps `value_usd`, `fx_rate`, `fx_rate_date` and
`fx_known_at` null, sets `converted = false`, records the reason in
`unconverted_reason`, keeps `asof_ts = acceptance_ts`, and is counted by QA.
Consumers must filter on `asof_ts <= t` (not `acceptance_ts`) when they use
`value_usd`, so a CAD value cannot appear before its rate was published. A
converted row's rate is the latest observation whose `rate_date` is on or before
its `period_end`; nothing else about the observation (its publication order, a
later restatement of the series) changes that choice.

### `ratios_pit` — one row per (cik, ratio, period_start, period_end, asof_ts)
| column | type |
|---|---|
| cik | VARCHAR(10) |
| ratio | VARCHAR (`roe`, `leverage`, `net_margin`) |
| period_start | DATE NULL |
| period_end | DATE |
| period_type | VARCHAR |
| asof_ts | TIMESTAMPTZ (max acceptance_ts of inputs used) |
| value | DOUBLE |
| currency | VARCHAR |
| numerator_field, numerator_accession | VARCHAR |
| numerator_acceptance_ts | TIMESTAMPTZ |
| denominator_field, denominator_accession | VARCHAR |
| denominator_acceptance_ts | TIMESTAMPTZ |

Invariant (dbt test `assert_ratio_inputs_not_from_future`): `numerator_acceptance_ts <= asof_ts AND denominator_acceptance_ts <= asof_ts`.

### `events_8k` — as `raw.events_8k`, plus `ticker`. `filings` — as `raw.filings`, plus `ticker`. `filings_text` — as `raw.filings_text`, plus `ticker` from `raw.universe`; its rows are known at the copied `acceptance_ts`, and no column of the text decides it (decision A-31).

## 8. Query semantics

- `asof(identifier, field, asof_ts, period="FY", n=1, *, db=None, currency=None) -> list[AsOfResult]`: candidates are rows with `acceptance_ts <= asof_ts` and `period_type = period`; per period keep the max `(acceptance_ts, version)`; order by `period_end` desc; first `n`. `identifier` is a ticker (case-insensitive) or a CIK (digits, zero-padded).
- `AsOfResult` fields: cik, ticker, field, value, unit, currency, period_start, period_end, period_type, accession, form, acceptance_ts, version, is_restatement, ts_imputed, restatement_kind, asof_ts (decision A-25, A-41). `acceptance_ts` is the filing's acceptance time in UTC. `asof_ts` is the row's own known time for a USD read (`max(acceptance_ts, fx_known_at)` in UTC) and `None` for a reported read; it is the field a consumer compares with its clock when it uses a converted value, never an approximation derived from `period_end`.
- `history(identifier, field, period=None, *, db=None, currency=None)` → every version, ordered by period_end, version. USD history returns only converted rows; a row with no usable rate is absent rather than null.
- `events(identifier, item=None, start=None, end=None)` → rows of `main.events_8k` by acceptance_ts, optionally filtered to one item code and to an inclusive acceptance-time range.
- `filing_text(identifier, *, item=None, start=None, end=None, db=None)` → rows of `main.filings_text` ordered by acceptance_ts, accession, document and section_order. `item="2.02"` keeps every section and exhibit of each filing whose `main.events_8k` rows carry that item (decision A-40), so Item 2.02 text is the join of the two tables on accession. Text is known at the filing's `acceptance_ts`; `ts_imputed` says that time was imputed.
- `issuers(*, db=None)` → `(cik, ticker)` pairs; `fields(identifier, *, db=None)` → the canonical fields the issuer has.
- `asof_ts` strings must carry a timezone (`Z` or offset); naive inputs are rejected with `ValueError`. Unknown or ambiguous tickers raise `LookupError` (`KeyError` is not used).
- `currency="USD"` reads `main.fundamentals_pit_usd` and applies the point-in-time rule to the row's `asof_ts` instead of `acceptance_ts`, returning `value_usd` in the same `AsOfResult` shape with `currency="USD"`, the reported unit with its currency replaced (`CAD` → `USD`, `CAD/shares` → `USD/shares`) and `asof_ts` filled in (decision A-32, A-41). `None` reads the reported values and leaves `asof_ts` null. A database built before the Phase 2 models raises `MissingTableError`, which REST answers as 501; a database without `main.filings_text` does the same for `filing_text`.
- The REST service exposes the same functions: `GET /asof`, `GET /history`, `GET /events`, `GET /text` and `GET /health`, taking `ticker` or `cik` (exactly one) and the same parameters. `/asof` and `/history` accept `currency=USD`; every `AsOfResponse` carries `asof_ts` (ISO-8601 UTC with `Z`, null for a reported read). OpenAPI is at `/docs`.

## 9. Determinism and export

`build --offline` must produce identical Parquet hashes across runs: fixed `ORDER BY` on every exported table, no build timestamps inside data files, fixed Parquet writer settings (compression, row group size). Build time and fetch range go only into `manifest.json`.

`export` writes one Parquet file per table. A Phase 1 database produces the
five Phase 1 files; a Phase 2 database adds the three Phase 2 files because the
models exist; a Phase 3 database adds `guidance.parquet` because
`main.guidance_pit` exists (nine Parquet files in total). Every export also
writes the slim `explorer.duckdb` database (decisions A-50, A-51):

| File | Source | Key (row order) |
|---|---|---|
| `fundamentals_pit.parquet` | `main.fundamentals_pit` | `cik, field, period_start, period_end, accession` |
| `ratios_pit.parquet` | `main.ratios_pit` | `cik, ratio, period_start, period_end, asof_ts` |
| `events_8k.parquet` | `main.events_8k` | `cik, accession, item_code` |
| `filings.parquet` | `main.filings` | `cik, accession` |
| `facts_raw.parquet` | `raw.facts_raw` | `cik, taxonomy, concept, unit, period_start, period_end, accession` |
| `fundamentals_pit_usd.parquet` | `main.fundamentals_pit_usd` | `cik, field, period_start, period_end, accession` |
| `filings_text.parquet` | `main.filings_text` | `accession, document, section_order, section` |
| `fx_daily.parquet` | `raw.fx_daily` | `series, rate_date` |
| `guidance.parquet` | `main.guidance_pit` | `cik, accession, document, source, item_no` |
| `explorer.duckdb` | materialised `main` tables | fixed order per table; no raw tables or views |

`filings_text` uses a 10 000-row group instead of 100 000 because a section is
prose; every file is ZSTD-compressed. `explorer.duckdb` materialises the
tables in `EXPLORER_TABLES` (`fundamentals_pit`, `fundamentals_pit_usd`,
`ratios_pit`, `events_8k`, `filings`, `filings_text`, `universe`,
`guidance_pit`) in schema `main`; the optional tables (USD, text, universe and
guidance) are omitted when their source is absent, so a v1.0.0 or Phase 2
database still exports an explorer database it can read. The file is written
with one thread and the v1.2.0 compatibility setting, ZSTD segment padding
normalised, so two exports of the same database are byte-identical.

`manifest.json` lists every file with `table`, `file`, `rows`, `bytes` (the
file size), `sha256` and `schema`; the `filings_text` entry also carries
`text_bytes`, the uncompressed UTF-8 byte count of the section text, so a
release reviewer can see the size budget of the only table whose rows can be
arbitrarily long. It also carries `explorer_database` with the file name,
`bytes`, `sha256` and the materialised table list. The manifest's own
`build_timestamp`, `database` and `sec_fetch_range` are the only values that
change between two exports of the same database; the Parquet and
`explorer.duckdb` bytes do not. A v1.0.0 database exports the same five
Parquet files as before, a Phase 2 database eight, and a Phase 3 database nine
plus `explorer.duckdb` (which a Phase 2 export also writes because decision
A-51 precedes Phase 3 storage).

## 10. Testing

- Unit + property tests (Hypothesis) with no network; HTTP via respx; data via fixtures.
- Classic-bug tests (must exist, must be able to fail): restatement accepted after as-of not returned; period end before as-of but filed after excluded; property "no row after as-of"; dbt future-input test; IFRS and US GAAP concepts map to the same field; mixed-currency ratio rejected; a USD result is never known before either its filing's `acceptance_ts` or its rate's `known_at` (`tests/test_query_usd.py::test_usd_asof_ts_is_never_earlier_than_the_acceptance_time`).
- `@pytest.mark.network` tests are excluded from CI.

## 11. CI

GitHub Actions, workflow `ci.yml`, jobs `lint`, `types`, `tests`, `dbt` (required checks on `main`), on GitHub-hosted `ubuntu-24.04` runners (decision C-5). Each job installs with `uv sync --frozen`; `astral-sh/setup-uv` caches uv's package cache keyed on the committed `uv.lock`, and uv installs the interpreter pinned by `.python-version` (3.12). The four jobs run in parallel, each under a `timeout-minutes` cap, and only `pull_request` and pushes to `main` trigger the workflow; the workflow token is read-only (`permissions: contents: read`) and no secrets are used. Temp paths are under `$RUNNER_TEMP`, never a fixed shared path (decision A-14). Tests marked `network` are deselected. The self-hosted `edgar-pit-docker-1` container runner (decision C-4) was retired before the repository became public: on a public repository anyone's pull request can execute code, and hosted runners keep that code off the owner's machine (PLAYBOOK §7). Hosted minutes are included in the GitHub plan; the repo's own workflows do not run for forks' pushes.

## 12. Command line (Phase 2 surface)

```
edgarpit universe resolve [--universe CSV] (--offline --fixtures DIR | --data DIR) [--write]
edgarpit fetch --universe CSV --out DIR [--incremental] [--recheck-absent]
edgarpit fetch-text --db PATH --items 2.02 [--items ...] [--limit N] [--data ./data]
    [--recheck-absent]
edgarpit fx --out DIR
edgarpit build (--offline --fixtures DIR | --data DIR) --out DIR
edgarpit asof --db PATH (--cik CIK | --ticker T) --field F --asof TS
    [--period FY|Q] [--n N] [--currency USD] [--json]
edgarpit qa --db PATH
edgarpit export --db PATH --out DIR [--data DIR]
```

- `universe resolve` validates every ticker against SEC's `company_tickers.json`
  and fills missing CIKs; `--write` only when resolution is clean. With
  `--offline` it reads the cached copy under `--fixtures`.
- `fetch --incremental` fetches one submissions document per issuer and skips the
  issuers whose document is unchanged, reporting `skipped N unchanged`
  (decision A-34). Without the flag every requested document is fetched.
  `fetch` records 404s as absent manifest rows (decision A-52); a key whose
  newest row is absent is skipped and counted as `known missing` (separate
  from `not found this run`) unless `--recheck-absent` is given.
- `fetch-text` only fetches (decision A-37): it reads the 8-K filings whose
  `items` contain one of `--items` from the database at `--db` (needed only to
  choose accessions), writes their `-index-headers.html` and every referenced
  primary/`EX-99.1` document into the raw cache under `--data` (default
  `./data`), and stops after `--limit` filings when given. It never fetches a
  document that is already cached (decision A-30) and it never writes
  `raw.filings_text`: `edgarpit build` ingests the cached text. Absent 404
  indexes and documents are skipped and counted as `known missing` unless
  `--recheck-absent` is given; a later 200 supersedes the absent row.
- `fx` only fetches (decision A-37): it requests the `FXUSDCAD` history, stores
  the body in the raw cache at `--out` only when it differs from the latest
  cached copy, and prints the series, observation count, date range and whether
  a file was stored. A repeat run with an unchanged series adds no cache file.
- `build` ingests `raw.filings_text` from every cached `filing_index` and
  `raw.fx_daily` from the latest cached `fx` series, and creates both tables and
  their models empty when the cache holds no such endpoint, so a Phase 1 cache
  still builds (decision A-37).
- `asof --currency USD` reads `main.fundamentals_pit_usd` and applies the
  point-in-time rule to `asof_ts` (decisions A-32, A-41); the human and JSON
  output show `USD`. A database without that model exits 1 with the query's
  message.
- `qa` prints the Phase 2 sections after the existing sections: FX series
  coverage and staleness, USD converted/unconverted counts by currency and
  reason, `asof_ts` violations, and Item 2.02 text coverage (missing text,
  unsegmented share, zero-length and duplicate sections). It still exits 1 only
  on a key-uniqueness violation.
- `export --data DIR` takes the SEC fetch range from the raw cache manifest;
  without it the `build-info.json` beside the database supplies it. It writes
  `guidance.parquet` when `main.guidance_pit` exists and always writes
  `explorer.duckdb` (section 9); existing files in the output directory are
  left in place, so export to a fresh directory and read `manifest.json`.

Exit codes are `0` success, `1` a data or fetch failure and `2` a usage error
(bad flags, malformed timestamps, missing or malformed `SEC_USER_AGENT`). Every
failure prints a one-line cause to stderr. The scheduled refresh and weekly
release that call these commands are described in
[`docs/operations.md`](operations.md).

### Known limits

- **8-K text starts in 2014.** EDGAR's `-index-headers.html` pages do not exist
  for older filings, so an 8-K accepted before 2014 has no text; its items are
  still events.
- **The universe is SEC-only.** A company listed only on the TSX files nothing
  with the SEC and is outside the dataset, however large it is.
- **FX before 2017-01-03 is not converted.** The Bank of Canada's `FXUSDCAD`
  series starts then; an earlier period end keeps `value_usd` null and
  `unconverted_reason='no_rate'` (decision A-39).

## 13. Phase 3 — guidance records and the LLM provider (decisions A-45, A-46)

Phase 3 extracts forward-looking numeric guidance from press releases (`EX-99.1`
exhibits of 8-K filings carrying Item 2.02). Only press releases are in scope.
Every guidance row is known at its filing's `acceptance_ts` and nothing else:
`period_type`, `fiscal_year` and `fiscal_quarter` describe the period the
guidance is about, never when it became public. In the build, the regex baseline
and cached LLM replay run over every `EX-99.1` document in `main.filings_text`;
the selection to Item 2.02 press releases happens when `fetch-text --items 2.02`
fills the cache (and `extract-guidance` selects Item 2.02 filings from the
database).

### `raw.guidance` — one row per extracted guidance item (decision A-45)

`GuidanceSchema` in `edgarpit/schemas.py` validates the frame; the schema is
part of the staging contract in `SCHEMAS`/`COLUMNS`/`DUCKDB_TYPES`, and
`tests/fixtures/staging/guidance.csv` mirrors it. `GUIDANCE_COLUMNS` and
`GUIDANCE_DUCKDB_TYPES` carry the same order and DuckDB types. `load.load_tables`
validates `guidance` with the other five raw tables and loads it in the same
transaction; `build` derives it from cached LLM responses and the regex baseline
and loads an empty contract frame when there are no sources.

| column | type | notes |
|---|---|---|
| cik | VARCHAR(10) | zero-padded issuer CIK |
| accession | VARCHAR | `NNNNNNNNNN-YY-NNNNNN` |
| document | VARCHAR | the `EX-99.1` file name (e.g. `a8kexhibit991.htm`) |
| acceptance_ts | TIMESTAMPTZ | copied from `raw.filings`; the only thing that decides when guidance is known |
| ts_imputed | BOOLEAN | copied from `raw.filings` |
| source | VARCHAR | `llm` \| `regex` |
| extractor_version | VARCHAR | prompt or pattern-set version, e.g. `prompt-v4`, `regex-v4` |
| item_no | INTEGER | 1-based order within the document for that source |
| metric | VARCHAR | `revenue`, `eps_diluted`, `eps_adjusted`, `gross_margin`, `operating_margin`, `operating_income`, `net_income`, `ebitda_adjusted`, `capex`, `free_cash_flow`, `other` |
| metric_text | VARCHAR | the document's own label, verbatim |
| basis | VARCHAR | `gaap` \| `non_gaap` \| `unspecified` |
| period_type | VARCHAR | `FY` \| `Q` |
| fiscal_year | INTEGER | fiscal year in the issuer's calendar (year in which it ends) |
| fiscal_quarter | INTEGER NULL | 1-4 for a quarter; null exactly when `period_type = 'FY'` |
| low | DOUBLE NULL | lower bound in whole units, or percent points (42.5 = 42.5 %); null for an open end |
| high | DOUBLE NULL | upper bound; a point estimate has `low = high`; null for an open end |
| qualifier | VARCHAR | `range` \| `point` \| `approximately` \| `at_least` \| `at_most` |
| unit | VARCHAR | `USD` \| `CAD` \| `USD/shares` \| `CAD/shares` \| `percent` |
| currency | VARCHAR NULL | `USD` \| `CAD`; null exactly when `unit = 'percent'` |
| evidence | VARCHAR | verbatim sentence from the cleaned text, 1-500 characters, a substring of it |

Unique key: `(accession, document, source, item_no)`. Schema checks enforce the
enums, `item_no >= 1`, `fiscal_quarter` 1-4 and null exactly for `FY`,
`low <= high` whenever both bounds are present, `currency` null exactly for
`percent`, `evidence` length 1-500 and the unique key. Amounts are whole units
(never thousands or millions); percentages are percent points.

### `main.guidance_pit` — `raw.guidance` plus `ticker`

The dbt model `transform/models/guidance_pit.sql` is `raw.guidance` with
`ticker` attached from `raw.universe` (one `VARCHAR NULL` column, left join on
`cik`), same rows and key as `raw.guidance`; a CIK outside the universe keeps a
null ticker. Schema tests cover its columns and unique key
`(accession, document, source, item_no)`; singular tests
`assert_guidance_currency_matches_unit`, `assert_guidance_evidence_length`,
`assert_guidance_fiscal_quarter_matches_period_type`,
`assert_guidance_low_le_high` and `assert_guidance_no_lookahead` enforce the
A-45 rules. The no-lookahead test has a test-only `inject_future_guidance`
control that adds a row with a future `acceptance_ts`; the build must fail the
test, proving the check can detect lookahead. `main.guidance_pit` is the table
behind the Python query, REST, explorer, export and QA surfaces (section 17).

### LLM provider and recorded-response rule (decision A-46)

`edgarpit/llm/provider.py` freezes `Message(role, content)`,
`LLMResponse(content, finish_reason, prompt_tokens, completion_tokens)`,
`ProviderMode = Literal["recorded", "record", "live"]`, `LLMProvider`,
`request_key`, `LLMProviderError`, `LLMAllowanceExhaustedError` and
`MissingRecordingError`.

- **Settings from the environment only:** `LLM_BASE_URL`, `LLM_MODEL`,
  `LLM_API_KEY` (a `SecretStr`; never logged, never stored, never in a
  representation) and the optional `LLM_EXTRA_HEADERS` (a JSON object of header
  names to values) and `LLM_TIMEOUT_SECONDS` (per-request timeout in seconds,
  default 300, must be positive). `.env.example` carries placeholders only
  (`LLM_MODEL=<model-id>`). These settings are read through
  `edgarpit.config.Settings`; `.env` is loaded by the settings layer (pass
  `--env-file` to the recorder or let Settings read it), never sourced in a
  shell because JSON headers would lose their quotes.
- **Why the provider is configurable and never named:** the model id and
  endpoint are configuration, not code (decision U-2). Any
  Chat-Completions-compatible endpoint works through `LLM_*`, the owner's
  `.env` is the only place the model id appears, and the repository, stored
  responses, logs, request keys and docs carry no vendor or model name. The
  stored body and request key are sufficient to replay a response without the
  endpoint or a key, so the evaluation and offline build are reproducible
  without naming a provider; the scores describe the shipped extractor version
  and recorded responses, not a named model.
- **Request key:** `<accession>__<request-sha12>`, where the 12 lowercase hex
  characters are the beginning of the SHA-256 of the canonical request JSON
  (sorted keys) covering the messages, temperature and `extractor_version`, and
  **not** the model id. The same request therefore maps to the same cached
  response whatever model id is configured; use a separate raw cache to record
  a different model or configuration.
- **Raw cache:** the `llm` endpoint stores responses at
  `raw/llm/<cik10>/<accession>__<request-sha12>/<fetched_at>.json.zst` (plain in
  fixtures) with ordinary manifest rows and `verify` coverage. The stored body
  keeps only `content`, `finish_reason`, `prompt_tokens` and
  `completion_tokens`: never the model name, response headers or key.
- **Modes:** `recorded` (default; reads the latest cached body for the key and
  raises `MissingRecordingError` naming the key when absent), `record` and
  `live` (POST `{LLM_BASE_URL}/chat/completions` with the bearer key, JSON
  response format, model, messages, temperature 0 and max tokens, and the
  configured timeout; at most 1 request per second through the repository
  limiter with tenacity retries on 5xx and timeouts and one short retry on 429
  with a wait capped at 5 s, never retrying other 4xx). A cached response is
  reused in every mode, so a request is never paid for twice. A response whose
  `finish_reason` is not `stop` is never stored or reused and is reported as an
  `LLMProviderError`; a persistent 429 raises `LLMAllowanceExhaustedError`,
  which stops `extract-guidance` at that document with the counts so far, and
  the cache keeps every response recorded before it. Missing live settings
  raise `LLMProviderError` naming the missing variable and never its value; a
  non-JSON body or empty choice raises too.
- **Build stays a function of the raw cache (A-37):** `build` derives
  `raw.guidance` source `llm` rows by computing the request key for the
  current `PROMPT_VERSION` over every `EX-99.1` document in `filings_text` and
  replaying cached responses that match it (responses for another prompt
  version or another text are ignored), and source `regex` rows from the
  deterministic baseline over the same texts (decision A-47). `extract-guidance`
  in `record`/`live` mode fills the `llm` cache; its `recorded` dry run reads
  the same cache without writing. Recorded responses for the evaluation set
  live in `tests/fixtures/guidance/raw/` (`llm/**` plus its manifest, 256
  recordings); responses for the fixture issuers' press releases live in
  `tests/fixtures/sec/raw/llm/**` (12 recordings), so the offline build
  exercises the LLM path without a key.

## 14. Extraction and normaliser rules (decision A-47)

- **Prompt:** `edgarpit/guidance/prompts/<version>.md` carries the instructions
  and JSON output schema for A-45 items with short worked examples written from
  scratch and no model or vendor names. `PROMPT_VERSION = "prompt-v4"` names
  the active version; `prompt-v1.md`, `prompt-v2.md`, `prompt-v3.md` and
  `prompt-v4.md` are kept, and tuned versions add files and bump the constant.
- **Message selection:** `build_messages(text)` returns the system message
  (instructions/schema) plus one user message with the cleaned text passages,
  guidance-bearing sentences first (sentences with outlook/guidance/expects/
  anticipates/forecast/range wording and a number) and the rest after, capped
  at `TEXT_CHAR_BUDGET = 16000` characters (about 4 000 input tokens). The
  extractor requests `MAX_OUTPUT_TOKENS = 65536` output tokens because an
  endpoint may spend part of its output budget on internal reasoning before
  emitting the JSON body.
- **`parse_response(content, text, ctx)`:** accepts strict JSON (or a JSON
  object in a Markdown code fence), validates every item against the A-45 JSON
  schema, normalises amounts, units, periods and metrics through
  `edgarpit/guidance/normalize.py`, drops and counts schema/normalisation
  failures (`dropped_invalid`), and drops and counts any item whose `evidence`
  is not a substring of the cleaned `text` ignoring whitespace
  (`dropped_no_evidence`) — the hallucination guard. A kept item's evidence is
  the original text span matched by the whitespace-normalised search, so it is
  always a literal substring of the cleaned text, 1-500 characters. Kept items
  are numbered 1..n in document order in `item_no`. It returns a Polars frame
  valid under `GuidanceSchema` with `source="llm"` and
  `extractor_version=PROMPT_VERSION`, plus
  `ExtractStats(items, dropped_no_evidence, dropped_invalid)`. `DocContext`
  carries `cik`, `accession`, `document`, `acceptance_ts`, `ts_imputed`,
  `fiscal_year_end_month` and `document_date`.
- **`extract_llm(text, ctx, provider)`:** exactly one provider call per
  document (`build_messages` → `provider.complete(..., max_tokens=MAX_OUTPUT_TOKENS,
  extractor_version=PROMPT_VERSION)` → `parse_response`).
- **Regex baseline:** `REGEX_VERSION = "regex-v4"`; `extract_regex(text, ctx)`
  is deterministic over the same cleaned text and normaliser, produces a frame
  valid under `GuidanceSchema` with `source="regex"` and
  `extractor_version=REGEX_VERSION`, and `item_no` numbered in document order.
  It recognises prose expectation shapes and tab-separated table rows under an
  `Outlook`/`Guidance` heading, uses the shared normaliser, and skips sentences
  or rows that refer to analysts/consensus or reported historical results; its
  evidence is the matched sentence or tab line verbatim (capped at 500
  characters), and it makes no network or provider calls.
- **Normaliser (shared):**
  - `normalize_amount(value, scale, unit_hint) -> (amount, unit, currency)`:
    handles thousands/millions/billions, `k`, `M`, `B`, `bn`, `mm`, commas,
    unicode minus and parentheses as negative; per-share amounts keep
    `USD/shares`/`CAD/shares`; percentages become percent points with unit
    `percent` and currency null; currency comes from `$`/`US$`/`C$`/`CAD`/`USD`
    or the hint; an unknown scale, unit or ambiguous currency raises
    `ValueError`.
  - `parse_period(text, *, fiscal_year_end_month, document_date) -> PeriodRef |
    None`: parses fiscal-year, quarter and relative wording in the issuer's
    fiscal calendar. A fiscal year is numbered by the calendar year in which it
    ends (Apple's year ending September 2026 is FY2026; a December filer's
    FY2026 ends in December 2026; an October filer's FY2026 ends in October
    2026) and Q1 is the first quarter of that fiscal year. `next quarter` is
    resolved from `document_date` and `fiscal_year_end_month`; the second half
    returns `None` because half-year guidance is outside the A-45 shape. An
    invalid `fiscal_year_end_month` raises `ValueError`.
  - `normalize_metric(label) -> (metric, basis)`: a documented synonym table
    maps labels to the A-45 metric enum and basis (net sales/revenues/total
    revenue → `revenue`; adjusted or non-GAAP EPS → `eps_adjusted`/`non_gaap`;
    diluted or GAAP EPS → `eps_diluted`/`gaap`; gross margin, operating margin,
    operating income, net income, adjusted EBITDA, capital expenditures and
    free cash flow to their enum values; unknown labels → `other` with
    `unspecified`). Matching ignores case, punctuation and filler words; an
    explicit basis marker overrides the default. The regex baseline also
    applies basis context across nearby labels in the same sentence or row.

## 15. Reference set and labelling (decisions A-48, U-3)

The evaluation set is 160 press releases sampled deterministically (seed
`20261221`) from the live build's `EX-99.1` documents of Item 2.02 filings
accepted 2014-06-01 or later: at most two per issuer, spread over years, every
Canadian issuer that files 8-Ks included, and split by issuer into `dev`
(about 30 %) and `test` (about 70 %) so no issuer is in both splits. Committed
under `tests/fixtures/guidance/`:

- `sample.csv` — `accession`, `document`, `cik`, `ticker`, `split`, plus the
  sampling metadata (country, acceptance time, fiscal year-end month, document
  date);
- `docs/<accession>__<document>.txt` — the exact cleaned text that is labelled;
- `gold.jsonl` — one JSON object per document with the identifiers
  (`accession`, `document`, `cik`, `ticker`, `split`), `has_guidance`,
  `items` in the A-45 content shape (no `source`, `extractor_version` or
  `item_no`) and `notes`.

**Decision U-3 (reference labels, disclosed):** the 160 labels in
`gold.jsonl` are a **reference set produced by an LLM annotator (a different
model from the extractor under evaluation) and not reviewed by a person**.
Every score against them is **agreement with those reference labels**, never
accuracy against human judgement; agreement between two models can share the
same blind spots. This does not meet PRD FR-3.2's "hand-labeled" requirement;
the deviation is recorded in [`docs/epic-09-evaluation.md`](epic-09-evaluation.md)
and the v2.0.0 release notes. Every `notes` value begins
`reference label: LLM annotator, not human-reviewed`; annotator notes follow
where present. No vendor or model names appear in the fixtures or reports.

`tests/doubles.py` models a row as `GuidanceRow` and builds validated
`raw.guidance` / `main.guidance_pit` frames and a Phase 3 database with
`guidance_frame()`, `main_guidance_pit_frame()` and `build_phase3_db()`.

The owner labels with `edgarpit label` into the git-ignored
`labels/gold.jsonl` of the main checkout; ≥ 150 labelled documents opens the
human gate `labels`. The labeller walks unlabelled documents in sample order,
shows highlighted candidate sentences first, pre-fills items from the
normaliser, and writes each confirmed document immediately and atomically to
the gold JSONL (temp file + rename), so a crash never loses finished work;
`--check` validates a gold file and exits 1 on problems.

## 16. Evaluation (decisions A-49, U-3)

- **Matching:** a predicted item matches a reference item when `(metric,
  period_type, fiscal_year, fiscal_quarter)` agree; matching is one-to-one and
  greedy by evidence token overlap with a deterministic tie-break. Pairs cover
  unmatched predictions (spurious) and unmatched reference items (missed).
- **Metrics:** per source: item precision, recall and F1; exact-match rate per
  field over matched pairs (`low`/`high` within 0.5 % relative, null matches
  only null, all other fields exact); document-level guidance-presence
  agreement; bootstrap 95 % intervals over documents with 1,000 resamples and
  seed 0; and a confusion summary of the most common error kinds. All scores
  are **agreement with the reference labels, not accuracy** (decision U-3).
- **Split discipline:** tuning uses `dev` only; `edgarpit eval-guidance --split
  test` refuses (exit 2) without `--final`, and the final numbers are produced
  once. Output is `reports/guidance-eval.json`, `reports/guidance-eval.md` and
  [`docs/epic-09-evaluation.md`](epic-09-evaluation.md); the committed JSON and
  Markdown are guarded by `tests/test_guidance_eval_report.py`, which replays
  the evaluation from the recorded responses and compares every deterministic
  field.
- **Replay only:** `eval-guidance --source llm` replays recorded responses
  from `--recorded` (the committed fixture root `tests/fixtures/guidance/raw`)
  and never makes a live call; `--source regex` runs the deterministic baseline
  directly on `--docs`; `--source both` does both. The final `prompt-v4` and
  `regex-v4` test scores are agreement F1 0.851 vs 0.410 (see the evaluation
  document).

## 17. Read surface, release and QA (decision A-50)

- **Python:** `query.guidance(identifier, asof_ts, *, metric=None,
  source="llm", db=None)` returns `list[GuidanceResult]` for each
  `(metric, period_type, fiscal_year, fiscal_quarter)` — the latest rows with
  `acceptance_ts <= asof_ts` (ties broken by ascending `accession` then
  `item_no`), ordered by `(metric, period_type, fiscal_year, fiscal_quarter)`,
  from `main.guidance_pit`. `identifier` is a case-insensitive ticker or a CIK;
  `asof_ts` is an aware datetime or ISO-8601 string with `Z` or an offset;
  `metric` optionally filters to one A-45 metric (an unknown metric returns an
  empty list); `source` is `llm` (default) or `regex`. `GuidanceResult` carries
  every `main.guidance_pit` column including `ticker`, `source`,
  `extractor_version`, `item_no`, `metric`, `metric_text`, `basis`,
  `period_type`, `fiscal_year`, `fiscal_quarter`, `low`, `high`, `qualifier`,
  `unit`, `currency` (null for percent), `evidence`, `acceptance_ts` and
  `ts_imputed`. Raises `LookupError` for an unknown or ambiguous identifier,
  `ValueError` for an unsupported source or bad/naive timestamp, and
  `MissingTableError` when the database has no `main.guidance_pit` (a database
  built before guidance storage).
- **REST:** `GET /guidance` mirrors the query with `asof` (required, aware
  ISO-8601), exactly one of `ticker` or `cik`, optional `metric`, and `source`
  `llm` (default) or `regex`; it returns a list of `GuidanceResponse` objects
  with the same fields (`acceptance_ts` and UTC with `Z`). An issuer with no
  matching guidance returns `[]`, unknown issuers answer **404**, bad/naive
  timestamps or missing/duplicate identifiers answer **422**, and a database
  without `main.guidance_pit` answers **501** naming the model.
- **Explorer:** a "Guidance" panel appears only when `main.guidance_pit`
  exists; it has a `Guidance source` selector (`all`, `llm`, `regex`) and shows
  the latest guidance known at the chosen as-of as a table plus cards with
  bounds, unit, qualifier, evidence and a link to the filing index page. A
  database without the table hides the panel and a v1.x/v2 database keeps
  rendering as before.
- **Export:** `guidance.parquet` is written when `main.guidance_pit` exists
  (nine Parquet files for a Phase 3 database), and `explorer.duckdb`
  materialises the `main` tables including optional `guidance_pit` and
  `universe`, with no raw tables or views; `manifest.json` records the
  `explorer_database` entry (`file`, `bytes`, `sha256`, `tables`). A v1.0.0
  database still exports five Parquet files, a Phase 2 database eight, and the
  export remains byte-deterministic for a fixed database (section 9).
- **QA:** the guidance section reports item counts by `(source, metric,
  fiscal_year)`, evidence not found in the cleaned document text (must be
  zero), `low > high` violations and unit/metric inconsistencies. `low > high`
  is a key violation and makes `qa` exit 1; evidence-missing and unit/metric
  inconsistencies are reported as counts and lists. A database without
  `main.guidance_pit` renders the section as `not built`.
- **CLI:** `edgarpit guidance --db DB (--ticker T | --cik C) --asof TS
  [--metric M] [--source llm|regex] [--json]` prints the latest items as text
  or JSON; `edgarpit extract-guidance` runs the LLM source in `recorded`
  (default), `record` or `live` mode and the regex source as a dry run,
  reporting documents, requests, cached, items, dropped and failures; the
  evaluation commands are in section 18.
- **Live run:** the full-universe LLM run covers Item 2.02 press releases
  accepted 2022-01-01 or later, capped at 3,000 requests, after the
  reference-set recordings; a second run makes zero requests because every
  response is cached. Its numbers are recorded in
  [`reports/guidance-live-run.json`](../reports/guidance-live-run.json) and
  [`docs/epic-08-guidance-extraction.md`](epic-08-guidance-extraction.md).

## 18. Phase 3 command line

```
edgarpit label --sample PATH --gold PATH [--docs DIR] [--check]
edgarpit extract-guidance --db PATH --data DIR --source llm|regex
    [--mode recorded|record|live] [--since DATE] [--limit N]
edgarpit eval-guidance --gold PATH --docs DIR --source llm|regex|both
    [--split dev|test] [--final] [--recorded DIR] [--out DIR]
edgarpit guidance --db PATH (--cik CIK | --ticker T) --asof TS
    [--metric M] [--source llm|regex] [--json]
```

- `label` defaults `--docs` to `tests/fixtures/guidance/docs`; without
  `--check` both `--sample` and `--gold` are required; `--check --gold PATH`
  validates and counts an existing gold file and exits 1 on problems.
- `extract-guidance` requires `--db`, `--data` and `--source`; `--mode`
  defaults to `recorded`; `--since` (UTC date) and `--limit` select documents;
  it prints `documents`, `requests`, `cached`, `items`, `dropped` and
  `failures`.
- `eval-guidance` requires `--gold`, `--docs` and `--source`; `--split`
  defaults to `dev`; `--split test` without `--final` is refused with exit 2;
  `--recorded` is required for the `llm` source and never calls live;
  `--out` defaults to `reports/`.
- `guidance` requires exactly one of `--cik` or `--ticker`, defaults
  `--source` to `llm` and prints JSON with `--json`.

Each command registration in `edgarpit/cli.py` delegates to its module function
(`label.run_labeller` / `label.check_gold`, `run.extract_guidance`,
`cli_eval.run_eval`, `cli_query.run_guidance_query`); all four are
implemented. Errors are printed as a one-line cause and mapped to exit 2 at the
CLI boundary.
