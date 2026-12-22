-- fiscal_quarter is null exactly when period_type = 'FY' and 1-4 for a
-- quarter (decision A-45).
select *
from {{ ref('guidance_pit') }}
where (period_type = 'FY') <> (fiscal_quarter is null)
   or fiscal_quarter < 1
   or fiscal_quarter > 4
