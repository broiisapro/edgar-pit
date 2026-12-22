-- A guidance range or point estimate cannot have its lower bound above the
-- upper bound (decision A-45). Open-ended rows leave one bound null.
select *
from {{ ref('guidance_pit') }}
where low is not null
  and high is not null
  and low > high
