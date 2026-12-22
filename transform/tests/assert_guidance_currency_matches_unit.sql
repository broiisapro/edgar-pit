-- currency is null exactly when unit = 'percent' (decision A-45).
select *
from {{ ref('guidance_pit') }}
where (unit = 'percent') <> (currency is null)
