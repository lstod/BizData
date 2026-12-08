-- Whether a given week can be read at all, which is a different question from whether
-- the work went well.
--
--   psql "$BIZDATA_DSN" -f db/views/portfolio_coverage_v1.sql
--
-- The first view in the chain, and the one everything else is filtered by:
--
--   portfolio_coverage_v1              one row per week, firm-wide      <- here
--   engagement_burn_v1                 engagement x period, measured
--   engagement_financials_v1           engagement x period, billed
--   engagement_health_components_v1    engagement x period x component
--   engagement_health_v1               engagement x period
--
-- Mess case 7 empties a week firm-wide — an offsite, or the tracker being down — and the
-- naive read is that portfolio delivery collapsed. Every trailing run rate in
-- engagement_burn_v1 excludes the weeks this view flags, and get_time_summary's
-- data_completeness block is these same numbers. One definition, two consumers.
--
-- Excluding an unreadable week from a run rate is a measurement correction: the data is
-- not there to average. It is not the step-6 rule about never calling that week a
-- delivery slowdown, which stays in assemble-delivery-pack.
--
-- Written at step 2 inside engagement_health_v1.sql and moved to its own file at step 3,
-- unchanged, when engagement_burn_v1 became a second consumer and the load order had to
-- put this first.
--
-- Under per-caller scoping the query itself moved into firm_coverage_weeks() in
-- db/definer.sql, unchanged, because coverage is firm-wide by definition: is this week
-- readable is not answerable from one partner's engagements, and a scoped answer would
-- move the run rates of the engagements they do see. The function returns week-level
-- counts only. This view keeps the name and the columns every consumer reads, runs as the
-- caller like every other view (security_invoker, declared here because create or
-- replace without WITH resets it), and returns nothing when there is no caller.

create or replace view portfolio_coverage_v1 with (security_invoker = true) as
select
    week_start,
    week_end,
    engagements_active,
    engagements_reporting,
    pct_active_reporting,
    firm_wide_gap
from firm_coverage_weeks()
where nullif(current_setting('app.person_id', true), '') is not null;
