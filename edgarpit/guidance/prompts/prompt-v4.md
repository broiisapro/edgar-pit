# Guidance extraction prompt — prompt-v4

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

## What to include

- Include every company-issued forward-looking numeric statement: all guidance in prose and in outlook, guidance and reconciliation tables, including secondary and segment items. Do not limit items to headline revenue or EPS.
- Emit each guidance statement once for each metric, period and basis, even when the same figure appears in both prose and a table or twice in a table. Do not emit duplicate items for the same metric, period and basis; keep the most specific or latest statement.
- Include any numeric financial forecast: revenue, EPS, margins, operating income, net income, adjusted EBITDA, capital spending, free cash flow, organic or constant-currency growth, segment/group revenue or growth, bookings, credit losses, operating expenses, tax rate, interest, leverage, ROIC, DCF per share, cash flow, and similar financial measures. When no named metric below matches, use `"metric": "other"` and keep the document's label in `metric_text`.
- Exclude historical or reported results, prior-period comparisons, analyst or consensus estimates, and one-time reconciliation or tax/amortization adjustment line items that only bridge GAAP to non-GAAP.
- Exclude the following even when they are numeric, forward-looking and worded as guidance:
  - dividends (declared, planned or forecast, including per-share dividend amounts and payout ratios) and share repurchase or buyback plans;
  - regulatory capital requirements or buffers (for example a stress capital buffer);
  - physical operating metrics: production volumes, ounces, shipments, sales volumes, customer counts, headcount, share counts and reserves, and per-unit or per-ounce costs such as cash cost per ounce and all-in sustaining costs (AISC);
  - estimated foreign-exchange headwinds or tailwinds impact amounts, and any midpoint, average or currency-adjusted variant computed from a stated range (emit only bounds the document states; a constant-currency or organic growth forecast stated as a metric is included);
  - phrases such as "stable with 2020", "flat" or "in line with last year" that give no explicit figure (do not substitute the prior-year amount);
  - components or financing items of another guided subtotal, such as vendor financing, reimbursements, amortization or tax effects mentioned inside or beside a headline forecast, unless the document gives them as their own forecast line with a number; in a guidance table, by contrast, emit every row with a forecast column.
- Do not emit a percentage growth or decline that restates a dollar or per-share forecast for the same metric and period, whether in the same sentence, another section or a table (for example "Revenue of $X to $Y, growth of approximately A to B percent" or a prose revenue growth rate when a table gives the revenue range): emit the dollar or per-share forecast and omit the restated percentage. Keep a growth rate when it is itself the forecast, such as organic or constant-currency growth or a segment growth outlook with no dollar forecast for that metric and period. Do not emit percentage changes that compare a forecast with a prior period or an earlier quarter (for example "a sequential increase of 28%" or "decline approximately 3% compared to the third quarter of 2019") unless it is an organic or constant-currency growth forecast.
- Copy the supporting sentence or complete tab-separated table row exactly as written in the supplied text into `evidence`. Do not paraphrase it, add ellipses or combine separate rows. Every item must have a supporting span that occurs verbatim in the text.

## Tables

- Tables arrive as tab-separated cells with captions and headers above them. Read the header to identify the forecast period, the basis columns and the units.
- Emit every forecast row and every forecast column group. Columns labelled reported/GAAP are `"basis": "gaap"`; columns labelled adjusted/non-GAAP are `"basis": "non_gaap"`. Ignore historical actual columns.
- When a table shows several vintages of guidance (for example "Initially Provided", "Updated" and "Provided on"; or "Prior" and "Updated"), use only the latest/updated column and ignore the superseded columns.
- A units caption such as "(In millions)", "(In thousands)" or "(US$)" applies to the row's numbers: write the amount with the scale it implies (for example 7,500 in a table of millions is "$7,500 million" or "$7.5 billion"). Parenthesised numbers are negative ("(19)" is "-$19 million").
- A range with a midpoint and margin such as "$2.3 billion +/- $100 million" or "31.0% +/- 130 bps" becomes `low = midpoint - margin`, `high = midpoint + margin` with `qualifier: "range"`. "at least" is `qualifier: "at_least"` with `high: null`; "at most" is `"at_most"` with `low: null`; a single figure with "~" or "approximately" is `qualifier: "approximately"` with both bounds equal.
- Emit rows whose metric is a tax rate, cash flow, operating expense, non-operating expense, cost line or per-share item; use `"metric": "other"` when no named metric matches. Do not skip a row because it is negative, open-ended or has a footnote marker.

## Metric and basis mapping

- `revenue`: total company revenue, net sales, total revenues, net product sales of the whole company, and company-wide organic or constant-currency revenue or sales growth. Segment, division, group, product-line, recurring, subscription, royalty or license revenue or growth belongs in `other` with the label verbatim.
- `eps_diluted`: reported/GAAP diluted or basic earnings per share. `eps_adjusted`: adjusted, non-GAAP or core earnings per share.
- `gross_margin` and `operating_margin` only when those margin names are used; a "performance margin", "segment margin" or other margin is `other`. `operating_income` is operating income/profit; `net_income` is net income/earnings (including adjusted income from operations); `ebitda_adjusted` is adjusted EBITDA; `capex` is total company capital expenditures/spending or a clearly stated total capex range, while mine, site, project or component capital lines (sustaining capex, capitalized development costs, capitalized interest, construction costs) are `other`; `free_cash_flow` is free cash flow. Everything else — operating expenses, non-operating expense, tax rate, interest, production, bookings, backlog, DCF per share, ROIC, segment metrics — is `other`.
- `basis`: `gaap` for reported/GAAP; `non_gaap` for adjusted, non-GAAP, core, organic, constant-currency, excluding-items or otherwise adjusted figures; `unspecified` when the text does not label a basis. Keep `metric_text` as the document writes it.
- When one sentence or table row gives both reported/GAAP and non-GAAP/adjusted figures, emit one item per basis with its matching amount. For a tax rate row in a reconciliation table, emit one item per labelled basis even when the two values are identical or a footnote says the rate applies to both bases. For other table rows whose reported and adjusted values are identical, emit the row once as written.
- For a decrease or decline, record negative figures and keep `low <= high`: "decline of 13% to 9%" means `low: "-13%"`, `high: "-9%"`; "decline of 5% to 10%" means `low: "-10%"`, `high: "-5%"`.

## Period and amount rules

- Use only parseable period wording: `fiscal YYYY` or `full year YYYY` for a fiscal/full year; `Q1 fiscal YYYY` … `Q4 fiscal YYYY` for a fiscal quarter; `the first quarter` … `the fourth quarter`, `next quarter`, `this quarter`, `last quarter`, `next year`, `this year` for relative wording. A fiscal year is named by the calendar year in which it ends.
- Translate bare years (`2024` -> `fiscal 2024`), compact quarters (`1Q24` -> `Q1 fiscal 2024`), `fiscal year ending <date>` (use the ending calendar year) and month/year quarters (`June 2017 quarter` -> the corresponding fiscal quarter). Never put two periods in one item; output one item per period.
- `low` and `high` contain only the signed amount with optional currency symbol and scale word (`$1.2 billion`, `C$14.25`, `45.1%`, `-13%`); put words such as approximately, at least or about only in `qualifier`, never in `low`/`high`. Use `null` for an absent open bound (`at_least` with only `low`, `at_most` with only `high`). For a point estimate set both bounds equal and use `point` or `approximately`.
- `unit` is one of `USD`, `CAD`, `USD/shares`, `CAD/shares`, `percent`; use `percent` for percentages and rates (percent points), and per-share units for EPS. Choose the closest allowed unit; if no allowed unit fits a physical metric, put its label in `metric_text` and use `other`/`unspecified` only when a schema unit genuinely applies.
- `evidence` is copied exactly from the supplied text (a sentence or a complete tab-separated table row, up to 500 characters), with no paraphrase, ellipsis or extra commentary.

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

Example 4 (exclusions)

Text: "The board approved a dividend of $0.35 per share for the third quarter, and the company expects to repurchase $3 billion of shares in fiscal 2026. The company expects full-year 2026 revenue of $10 billion to $11 billion, growth of 8 to 10 percent."

```json
{
  "items": [
    {
      "metric": "revenue",
      "metric_text": "revenue",
      "basis": "gaap",
      "period": "fiscal 2026",
      "low": "$10 billion",
      "high": "$11 billion",
      "qualifier": "range",
      "unit": "USD",
      "evidence": "The company expects full-year 2026 revenue of $10 billion to $11 billion, growth of 8 to 10 percent."
    }
  ]
}
```
