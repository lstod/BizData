-- The two figures a caller's own rows cannot answer, served without handing over the rows.
--
-- Applied by scripts/seed.py after the grants and before the views, and again by
-- `seed.py --views-only`, so everything here is safe to run twice.
--
-- Row-level security scopes every engagement-bearing table to the caller (db/rls.sql), and
-- the views run as the caller (security_invoker). Two inputs to the per-engagement figures
-- are not about the caller's engagements, and computing them from the caller's subset
-- changes the figures for engagements the caller does see:
--
--   coverage        whether a week is readable at all is a firm-wide question (mess case
--                   7), and engagement_burn_v1 drops unreadable weeks from every run rate.
--                   Scoped, a partner's own quiet week reads as a firm-wide gap, or a real
--                   gap disappears, and their burn projections move.
--   days-to-pay     DSO is the client's payment behaviour across all its invoices,
--                   including those on engagements another partner leads. Scoped, the
--                   same engagement scores differently depending on who asks.
--
-- So each comes from a security-definer function owned by scope_definer, which can read
-- the four tables it needs (its own `using (true)` policies in db/rls.sql) and nothing
-- else, and is neither superuser nor BYPASSRLS. What leaves each function is the narrow
-- answer: week-level counts, and paid dates with days-to-pay for clients the caller
-- already works with. No engagement id, person id or amount comes out of either.
--
-- Both fail closed in their own body when current_person() (db/caller.sql) is null, rather
-- than relying on the view in front of them: anyone holding EXECUTE could call them
-- directly. scope_definer's EXECUTE on current_person() is granted in db/caller.sql, beside
-- the function; it reads the caller's token setting, which a definer function's own SET
-- clause does not change.
--
-- search_path is pinned to public with pg_temp named last. Left implicit, pg_temp is
-- searched first, and a caller who could create a temporary table called time_entries
-- would have a definer function read it instead. Naming it last closes that whatever
-- TEMP privilege a future role holds.
--
-- Bodies are single-quoted strings, quotes doubled, because server/db.py's splitter feeds
-- this file to the Data API and does not parse `$$`. No comments inside the bodies: they
-- would sit inside the string, and an apostrophe would end it.

grant usage on schema public to scope_definer;
grant select on time_entries, engagements, invoices, engagement_access to scope_definer;

-- Today's portfolio_coverage_v1, moved here unchanged apart from the closing guard. The
-- denominator is engagements contractually live that week, not everything marked active,
-- so the opening weeks of the window do not read as gaps. The 60% floor is the coverage
-- rule from the decision record and the one threshold in the chain that is not data: a
-- week nobody filed against is unreadable at any weighting of the score.
create or replace function firm_coverage_weeks()
returns table (
    week_start             date,
    week_end               date,
    engagements_active     bigint,
    engagements_reporting  bigint,
    pct_active_reporting   numeric,
    firm_wide_gap          boolean
)
language sql
stable
security definer
set search_path = public, pg_temp
as '
with bounds as (
    select min(entry_date) as first_day, max(entry_date) as last_day
    from time_entries
),

weeks as (
    select
        w::date                          as week_start,
        (w + interval ''6 days'')::date  as week_end
    from bounds b
    cross join generate_series(
        date_trunc(''week'', b.first_day::timestamp),
        date_trunc(''week'', b.last_day::timestamp),
        interval ''1 week''
    ) w
),

live as (
    select k.week_start, count(*) as engagements_active
    from weeks k
    join engagements e
      on e.status = ''active''
     and e.start_date <= k.week_end
     and e.end_date   >= k.week_start
    group by k.week_start
),

reporting as (
    select k.week_start, count(distinct t.engagement_id) as engagements_reporting
    from weeks k
    join time_entries t on t.entry_date between k.week_start and k.week_end
    join engagements e  on e.id = t.engagement_id and e.status = ''active''
    group by k.week_start
)

select
    k.week_start,
    k.week_end,
    coalesce(l.engagements_active, 0)     as engagements_active,
    coalesce(r.engagements_reporting, 0)  as engagements_reporting,
    case
        when coalesce(l.engagements_active, 0) = 0 then null
        else round(100.0 * coalesce(r.engagements_reporting, 0) / l.engagements_active, 1)
    end as pct_active_reporting,
    case
        when coalesce(l.engagements_active, 0) = 0 then false
        else coalesce(r.engagements_reporting, 0)::numeric / l.engagements_active < 0.60
    end as firm_wide_gap
from weeks k
left join live      l on l.week_start = k.week_start
left join reporting r on r.week_start = k.week_start
where (select current_person()) is not null
';

-- Every paid invoice at a client the caller has at least one engagement with, as the
-- client, the paid date and the days it took. engagement_financials_v1 averages these
-- into dso_days and dso_baseline_days exactly as it did over the whole table.
create or replace function client_payment_days()
returns table (
    client_id    integer,
    paid_at      date,
    days_to_pay  integer
)
language sql
stable
security definer
set search_path = public, pg_temp
as '
select
    e.client_id,
    i.paid_at,
    (i.paid_at - i.issued_at) as days_to_pay
from invoices i
join engagements e on e.id = i.engagement_id
where i.status = ''paid''
  and e.client_id in (
      select ce.client_id
      from engagement_access a
      join engagements ce on ce.id = a.engagement_id
      where a.person_id = (select current_person())
  )
';

alter function firm_coverage_weeks() owner to scope_definer;
alter function client_payment_days() owner to scope_definer;

-- New functions are executable by PUBLIC. Only the role the server reads as gets them.
revoke execute on function firm_coverage_weeks() from public;
revoke execute on function client_payment_days() from public;
grant execute on function firm_coverage_weeks() to mcp_readonly;
grant execute on function client_payment_days() to mcp_readonly;
