-- A guidance row is known at its filing's acceptance time and no earlier:
-- acceptance_ts and ts_imputed must equal raw.filings for the accession
-- (decision A-45). The `inject_future_guidance` build adds a lookahead row to
-- prove this test can fail.
select *
from {{ ref('guidance_pit') }} as guidance
left join {{ source('raw', 'filings') }} as filings
    on filings.accession = guidance.accession
where filings.accession is null
   or guidance.acceptance_ts <> filings.acceptance_ts
   or guidance.ts_imputed <> filings.ts_imputed
