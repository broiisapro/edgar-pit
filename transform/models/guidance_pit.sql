{% set inject_future_guidance = var('inject_future_guidance', false) %}

-- Decision A-45: main.guidance_pit is raw.guidance plus the issuer ticker
-- joined from raw.universe (one VARCHAR NULL column, left join on cik); the
-- rows and key are unchanged.

with guidance as (

    select * from {{ source('raw', 'guidance') }}

    {% if inject_future_guidance %}
    -- Test-only control: duplicate the first item with a lookahead acceptance
    -- time and a distinct item_no. The no-lookahead singular test must fail
    -- (see tests/test_guidance_build.py).
    union all
    select
        * replace (
            acceptance_ts + interval '10 years' as acceptance_ts,
            item_no + 1000000 as item_no
        )
    from (
        select * from {{ source('raw', 'guidance') }}
        order by acceptance_ts, accession, document, source, item_no
        limit 1
    )
    {% endif %}

)

select
    guidance.*,
    universe.ticker
from guidance
left join {{ source('raw', 'universe') }} as universe
    on universe.cik = guidance.cik
