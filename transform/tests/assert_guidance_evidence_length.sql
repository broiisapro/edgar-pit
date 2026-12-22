-- evidence is the verbatim supporting sentence, 1-500 characters (decision A-45).
select *
from {{ ref('guidance_pit') }}
where length(evidence) < 1
   or length(evidence) > 500
