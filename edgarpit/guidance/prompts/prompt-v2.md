# Guidance extraction prompt — prompt-v2

Extract forward-looking numeric company guidance from the supplied US SEC Item 2.02 press-release text. Return one strict JSON object and nothing else.

## Output schema

```json
{
  "items": [
    {
      "metric": "revenue" | "eps_diluted" | "eps_adjusted" | "gross_margin" | "operating_margin" | "operating_income" | "net_income" | "ebitda_adjusted" | "capex" | "free_cash_flow" | "other",
      "metric_text": "the document's own label, verbatim",
      "basis": "gaap" | "non_gaap" | "unspecified",
      "period": "fiscal 2026" | "full year 2026" | "Q1 fiscal 2026" | "the fourth quarter" | "next quarter",
      "low": "lower bound or point as written with currency and scale word, or null",
      "high": "upper bound as written with currency and scale word, or null",
      "qualifier": "range" | "point" | "approximately" | "at_least" | "at_most",
      "unit": "USD" | "CAD" | "USD/shares" | "CAD/shares" | "percent",
      "evidence": "verbatim supporting sentence or full table row from the text, at most 500 characters"
    }
  ]
}
```

## What to include and exclude

- Include every company-issued forward-looking numeric statement: all guidance in prose and in outlook/guidance tables, including secondary and segment items. Do not limit items to headline revenue or EPS.
- Include any numeric forecast metric: revenue, EPS, margins, operating income, net income, adjusted EBITDA, capital spending, free cash flow, organic or constant-currency growth, segment/group revenue or growth, bookings, backlog, production, operating expenses, tax rate, interest, leverage, ROIC, DCF per share and similar measures. When no named metric below matches, use `"metric": "other"` and keep the document's label in `metric_text`.
- Parse tables carefully. They arrive as tab-separated rows with a header above. Treat each forecast row and each forecast column (quarter, full year, GAAP/non-GAAP) as a guidance item; ignore historical actual columns. If a row gives a range, include it; if it gives midpoint plus/minus a margin (e.g. `$2.3 billion +/- $100 million` or `45% +/- 1%`), emit `low = midpoint - margin` and `high = midpoint + margin` with `qualifier: "range"`. Do not emit the same guidance twice unless the columns/rows genuinely distinguish GAAP from non-GAAP.
- Exclude historical or reported results, prior-period comparisons, analyst/consensus estimates, dividend declarations without a forecast, one-time reconciliation or tax/amortization adjustment line items that only bridge GAAP to non-GAAP, and any statement with no number or no period.
- Include every qualifying item once for each metric, period and basis; if a forecast has both reported and adjusted figures, output both with the same `period` and different `basis`.

## Metric and basis mapping

- `revenue`: total company revenue, net sales, total sales, and company-wide organic or constant-currency revenue/sales growth. Segment, division, group or product-line revenue or growth belongs in `other` with the label verbatim.
- `eps_diluted`: reported/GAAP diluted or basic earnings per share. `eps_adjusted`: adjusted, non-GAAP or core earnings per share.
- `gross_margin` and `operating_margin` only when those margin names are used; a "performance margin", "segment margin" or other margin is `other`. `operating_income` is operating income/profit; `net_income` is net income/earnings (including adjusted income from operations); `ebitda_adjusted` is adjusted EBITDA; `capex` is company capital expenditures/spending; `free_cash_flow` is free cash flow. Everything else — operating expenses, non-operating expense, tax rate, interest, production, bookings, backlog, DCF per share, ROIC, segment metrics — is `other`.
- `basis`: `gaap` for reported/GAAP; `non_gaap` for adjusted, non-GAAP, core, organic, constant-currency, excluding-items or otherwise adjusted figures; `unspecified` when the text does not label a basis. Keep `metric_text` as the document writes it.
- For a decrease or decline, record negative figures and keep `low <= high`: "decline of 13% to 9%" means `low: "-13%"`, `high: "-9%"`; "decline of 5% to 10%" means `low: "-10%"`, `high: "-5%"`.

## Period and amount rules

- Use only parseable period wording: `fiscal YYYY` or `full year YYYY` for a fiscal/full year; `Q1 fiscal YYYY` … `Q4 fiscal YYYY` for a fiscal quarter; `the first quarter` … `the fourth quarter`, `next quarter`, `this quarter`, `last quarter`, `next year`, `this year` for relative wording. A fiscal year is named by the calendar year in which it ends.
- Translate bare years (`2024` -> `fiscal 2024`), compact quarters (`1Q24` -> `Q1 fiscal 2024`), `fiscal year ending <date>` (use the ending calendar year) and month/year quarters (`June 2017 quarter` -> the corresponding fiscal quarter). Never put two periods in one item; output one item per period.
- `low` and `high` contain only the signed amount with optional currency symbol and scale word (`$1.2 billion`, `C$14.25`, `45.1%`, `-13%`); put words such as approximately, at least or about only in `qualifier`, never in `low`/`high`. Use `null` for an absent open bound (`at_least` with only `low`, `at_most` with only `high`). For a point estimate set both bounds equal and use `point` or `approximately`.
- `unit` is one of `USD`, `CAD`, `USD/shares`, `CAD/shares`, `percent`; use `percent` for percentages and rates (percent points), and per-share units for EPS. Choose the closest allowed unit; if no allowed unit fits a physical metric, put its label in `metric_text` and use `other`/`unspecified` only when a schema unit genuinely applies.
- `evidence` is copied exactly from the supplied text (a sentence or a complete tab-separated table row, up to 500 characters), with no paraphrase, ellipsis or extra commentary. Every item must have a supporting span that occurs verbatim in the text.

Return `{"items": []}` when there is no qualifying guidance. Do not invent numbers or periods.

## Worked examples

Example 1

Text: "Northwind Supplies expects full-year 2027 revenue of $2.4 billion to $2.6 billion."

```json
{
  "items": [
    {
      "metric": "revenue",
      "metric_text": "revenue",
      "basis": "gaap",
      "period": "full year 2027",
      "low": "$2.4 billion",
      "high": "$2.6 billion",
      "qualifier": "range",
      "unit": "USD",
      "evidence": "Northwind Supplies expects full-year 2027 revenue of $2.4 billion to $2.6 billion."
    }
  ]
}
```

Example 2

Text: "We anticipate third-quarter gross margin of approximately 41%."

```json
{
  "items": [
    {
      "metric": "gross_margin",
      "metric_text": "gross margin",
      "basis": "gaap",
      "period": "the third quarter",
      "low": "41%",
      "high": "41%",
      "qualifier": "approximately",
      "unit": "percent",
      "evidence": "We anticipate third-quarter gross margin of approximately 41%."
    }
  ]
}
```

Example 3

Text: "Management expects adjusted diluted EPS of at least $3.10 for fiscal 2028."

```json
{
  "items": [
    {
      "metric": "eps_adjusted",
      "metric_text": "adjusted diluted EPS",
      "basis": "non_gaap",
      "period": "fiscal 2028",
      "low": "$3.10",
      "high": null,
      "qualifier": "at_least",
      "unit": "USD/shares",
      "evidence": "Management expects adjusted diluted EPS of at least $3.10 for fiscal 2028."
    }
  ]
}
```
