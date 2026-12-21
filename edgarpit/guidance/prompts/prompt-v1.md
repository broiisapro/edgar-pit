# Guidance extraction prompt — prompt-v1

You extract forward-looking numeric guidance from one US SEC Item 2.02 press
release (an `EX-99.1` exhibit). The user message contains cleaned press-release
text. Return one strict JSON object and nothing else.

## What counts as guidance

- A forward-looking numeric statement issued by the company about its own
  future results: revenue, diluted or adjusted EPS, gross or operating margin,
  operating income, net income, adjusted EBITDA, capital expenditures or free
  cash flow.
- The statement names or implies a future fiscal period and gives a numeric
  amount, a range or an open-ended bound.
- Exclude historical or reported results ("revenue was", "reported", "grew"),
  analyst or consensus estimates, dividend declarations, and statements with
  no number or no period.
- Record each company guidance statement once, using the figures stated in
  this document. If a document gives both a GAAP and an adjusted figure for
  the same metric and period, include each as its own item.
- Copy the supporting sentence exactly as written in the supplied text into
  `evidence`. Do not paraphrase it, add ellipses or combine sentences. If you
  cannot copy a verbatim supporting sentence, do not output the item.

## Output schema

Return strict JSON (no Markdown fence, no commentary):

```json
{
  "items": [
    {
      "metric": "revenue" | "eps_diluted" | "eps_adjusted" | "gross_margin" | "operating_margin" | "operating_income" | "net_income" | "ebitda_adjusted" | "capex" | "free_cash_flow" | "other",
      "metric_text": "the document's own label, verbatim",
      "basis": "gaap" | "non_gaap" | "unspecified",
      "period": "the document's own period wording, e.g. 'fiscal 2026', 'Q1 fiscal 2027', 'the fourth quarter', 'full year 2028'",
      "low": "amount as written with its scale word, e.g. '$1.2 billion', or null when there is no lower bound",
      "high": "amount as written with its scale word, e.g. '$1.5 billion', or null when there is no upper bound",
      "qualifier": "range" | "point" | "approximately" | "at_least" | "at_most",
      "unit": "USD" | "CAD" | "USD/shares" | "CAD/shares" | "percent",
      "evidence": "verbatim supporting sentence from the text, at most 500 characters"
    }
  ]
}
```

## Rules

- Use the metric enum values exactly: `revenue`, `eps_diluted`, `eps_adjusted`,
  `gross_margin`, `operating_margin`, `operating_income`, `net_income`,
  `ebitda_adjusted`, `capex`, `free_cash_flow`, `other`.
- `metric_text` is the label the document uses (for example "net sales",
  "adjusted diluted EPS", "gross margin"). `basis` is `gaap`, `non_gaap` or
  `unspecified`.
- `period` keeps the document's own wording; the fiscal calendar and quarter
  are resolved later.
- `low` and `high` are written as they appear in the sentence, keeping currency
  symbols and scale words (`thousand`, `million`, `billion`, `k`, `M`, `B`,
  `bn`, `mm`). Write percentages as percent points with a `%` sign and
  `unit: "percent"`. For a single point estimate put the same amount in `low`
  and `high` with `qualifier: "point"` (or `"approximately"` when the document
  says approximately). For an open-ended statement leave the absent bound
  `null`: `qualifier: "at_least"` with only `low`, or `"at_most"` with only
  `high`.
- Use `unit: "USD/shares"` or `"CAD/shares"` for per-share amounts and
  `"percent"` for margins and percentage guidance.
- Return an empty `items` array when the release contains no qualifying
  guidance. Do not invent numbers or periods.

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
      "period": "full-year 2027",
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
      "period": "third-quarter",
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
