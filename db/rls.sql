-- Row-level security: a caller sees the engagements they are on, and no caller sees nothing.
--
-- Applied by scripts/seed.py after db/access.sql and its rows, on every full seed. Every
-- policy is dropped before it is created, so running this file again by hand is safe.
--
-- The caller is the transaction-local setting app.person_id, which server/db.py sets with
-- set_config(..., true) in the same transaction as the query, resolved from the token
-- subject through principal_map. current_setting(..., true) returns null when it was never
-- set and '' after a transaction-local set has ended, and nullif folds both to null, so
-- every comparison below is null and every policy returns no rows. Failing closed is the
-- absence of a match, not a branch someone has to remember to write.
--
-- FORCE as well as ENABLE: without it the table owner skips the policies. Superusers and
-- BYPASSRLS roles skip them regardless, which is why the server refuses to query as one.
--
-- Every scoping policy is `to mcp_readonly`, never PUBLIC. scope_definer, which owns the
-- two cross-engagement functions in db/definer.sql, has to read whole tables, and a
-- PUBLIC policy would fire for it too and hand it the caller's subset instead. It gets
-- its own `using (true)` policies on exactly the four tables those functions read.
--
-- No `$$` anywhere: server/db.py's splitter feeds this file to the Data API one statement
-- at a time and does not parse dollar-quoted bodies.

alter table engagements       enable row level security;
alter table engagements       force  row level security;
alter table time_entries      enable row level security;
alter table time_entries      force  row level security;
alter table invoices          enable row level security;
alter table invoices          force  row level security;
alter table sow_line_items    enable row level security;
alter table sow_line_items    force  row level security;
alter table engagement_access enable row level security;
alter table engagement_access force  row level security;
alter table clients           enable row level security;
alter table clients           force  row level security;
alter table people            enable row level security;
alter table people            force  row level security;

-- The root of every other policy: a caller's own access rows. The rest key off this
-- table, so each of them inherits its answer rather than restating it.
drop policy if exists scope_by_caller on engagement_access;
create policy scope_by_caller on engagement_access
    for select to mcp_readonly
    using (person_id = nullif(current_setting('app.person_id', true), '')::int);

drop policy if exists scope_by_caller on engagements;
create policy scope_by_caller on engagements
    for select to mcp_readonly
    using (id in (
        select engagement_id from engagement_access
        where person_id = nullif(current_setting('app.person_id', true), '')::int));

drop policy if exists scope_by_caller on time_entries;
create policy scope_by_caller on time_entries
    for select to mcp_readonly
    using (engagement_id in (
        select engagement_id from engagement_access
        where person_id = nullif(current_setting('app.person_id', true), '')::int));

drop policy if exists scope_by_caller on invoices;
create policy scope_by_caller on invoices
    for select to mcp_readonly
    using (engagement_id in (
        select engagement_id from engagement_access
        where person_id = nullif(current_setting('app.person_id', true), '')::int));

drop policy if exists scope_by_caller on sow_line_items;
create policy scope_by_caller on sow_line_items
    for select to mcp_readonly
    using (engagement_id in (
        select engagement_id from engagement_access
        where person_id = nullif(current_setting('app.person_id', true), '')::int));

-- Clients reach the views only through a join on an engagement, so a client is visible
-- exactly when one of its engagements is. Reading engagements here applies that table's
-- policy, which is the point.
drop policy if exists scope_by_caller on clients;
create policy scope_by_caller on clients
    for select to mcp_readonly
    using (id in (select client_id from engagements));

-- people carries cost_rate and bill_rate, so a bare select with no caller must not return
-- it. The caller, plus everyone who filed time on an engagement the caller can see: that
-- is every person a view or query file joins to, so no join loses its row.
drop policy if exists scope_by_caller on people;
create policy scope_by_caller on people
    for select to mcp_readonly
    using (id in (select person_id from time_entries)
           or id = nullif(current_setting('app.person_id', true), '')::int);

-- scope_definer reads whole tables, and only from inside the functions it owns.
drop policy if exists scope_definer_reads_all on time_entries;
create policy scope_definer_reads_all on time_entries
    for select to scope_definer using (true);

drop policy if exists scope_definer_reads_all on engagements;
create policy scope_definer_reads_all on engagements
    for select to scope_definer using (true);

drop policy if exists scope_definer_reads_all on invoices;
create policy scope_definer_reads_all on invoices
    for select to scope_definer using (true);

drop policy if exists scope_definer_reads_all on engagement_access;
create policy scope_definer_reads_all on engagement_access
    for select to scope_definer using (true);
