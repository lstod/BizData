-- Who the caller is, decided inside Postgres from a token the read role cannot forge.
--
-- Applied by scripts/seed.py on every full seed, after db/access.sql and its rows and
-- before db/rls.sql, whose policies call current_person(). After access.sql because
-- db/schema.sql drops principal_map with CASCADE on every full seed, which takes the grant
-- on it with it, and a SQL function's string body is not dependency-tracked, so nothing
-- else would notice. Everything here is safe to run again.
--
-- The server sets the transaction-local setting app.caller_token to
-- v1.<kid>.<sub>.<exp>.<tag> (server/signer.py has the format). verify_caller() checks the
-- tag with pgcrypto against a key in caller_auth.caller_keys, checks the expiry against
-- statement_timestamp(), and resolves the subject through principal_map. Any session can
-- still write any setting it likes; what it cannot do without a key is write one that
-- verifies, so a leaked mcp_readonly password reads nothing.
--
-- The keys live in a schema of their own because public carries blanket and default
-- grants to mcp_readonly (db/seeds/mcp_readonly.sql): a key table there would be readable
-- the first time anyone ran `grant select on all tables` again. pgcrypto lives there too,
-- so mcp_readonly cannot call hmac() either.
--
-- Only caller_verifier, a NOLOGIN role that owns the two functions below and nothing else,
-- can read a key. scope_definer already owns two functions that read whole tables, and
-- handing it the key as well would widen what a bug in either of them exposes.
--
-- The schema and the key table persist across reseeds: `if not exists` here, and
-- db/schema.sql never touches caller_auth. A change to the table is an explicit `alter` in
-- this file. No seed deletes a key; the local seed upserts the dev key and the aws seed
-- writes none.
--
-- Bodies are single-quoted strings, quotes doubled, and there are no comments inside them,
-- for the same reasons as db/definer.sql: server/db.py's splitter does not parse `$$`, and
-- an apostrophe in a comment would end the string.

create schema if not exists caller_auth;
create extension if not exists pgcrypto with schema caller_auth;

create table if not exists caller_auth.caller_keys (
    kid         text        primary key,
    secret      bytea       not null check (length(secret) >= 32),
    not_before  timestamptz not null default now(),
    not_after   timestamptz
);

-- Stated as revokes rather than left as absences. Extensions grant EXECUTE to PUBLIC when
-- they are created, and an upgrade can add functions, so this runs on every seed.
revoke all on schema caller_auth from public;
revoke all on caller_auth.caller_keys from public;
revoke execute on all functions in schema caller_auth from public;

grant usage on schema caller_auth to caller_verifier;
grant select on caller_auth.caller_keys to caller_verifier;
grant execute on function caller_auth.hmac(bytea, bytea, text) to caller_verifier;
grant execute on function caller_auth.digest(bytea, text) to caller_verifier;
grant usage on schema public to caller_verifier;
grant select on public.principal_map to caller_verifier;

-- Zero rows unless every part checks out. The token is split on dots, which is only sound
-- because the signer refuses a kid or sub with anything outside [A-Za-z0-9_-]; the same
-- alphabets are checked here, so a token minted elsewhere is held to them too.
--
-- The expiry has to be in (now, now + 300 s]: a token is never accepted for more than five
-- minutes whatever minted it. The cast to bigint sits behind CASE so that a non-numeric
-- part is a missing row rather than an error, and the twelve-digit cap keeps it in range.
--
-- The tags are compared through their SHA-256 digests rather than directly. Text equality
-- stops at the first differing byte; hashing both sides first takes away the caller's
-- control over which byte that is.
create or replace function public.verify_caller(token text)
returns table (person_id integer, kind text)
language sql
stable
security definer
set search_path = public, pg_temp
as '
select m.person_id, m.kind
from (select string_to_array(token, ''.'') as p) t
join caller_auth.caller_keys k
  on k.kid = t.p[2]
 and k.not_before <= statement_timestamp()
 and (k.not_after is null or k.not_after > statement_timestamp())
join public.principal_map m on m.sub = t.p[3]
where cardinality(t.p) = 5
  and t.p[1] = ''v1''
  and t.p[2] ~ ''^[A-Za-z0-9_-]{1,32}$''
  and t.p[3] ~ ''^[A-Za-z0-9_-]{1,128}$''
  and t.p[5] ~ ''^[A-Za-z0-9_-]{43}$''
  and case
        when t.p[4] ~ ''^[0-9]{1,12}$''
        then t.p[4]::bigint >  extract(epoch from statement_timestamp())
         and t.p[4]::bigint <= extract(epoch from statement_timestamp()) + 300
        else false
      end
  and caller_auth.digest(convert_to(t.p[5], ''UTF8''), ''sha256'')
    = caller_auth.digest(
        convert_to(
          rtrim(translate(encode(
            caller_auth.hmac(convert_to(array_to_string(t.p[1:4], ''.''), ''UTF8''), k.secret, ''sha256''),
            ''base64''), ''+/'', ''-_''), ''=''),
          ''UTF8''),
        ''sha256'')
';

-- What every policy and both definer functions call, as `(select current_person())` so the
-- planner runs it once per policy as an InitPlan rather than once per row. Null when the
-- setting is unset, empty or anything that does not verify, and every comparison against
-- null is false, so no caller sees no rows.
create or replace function public.current_person()
returns integer
language sql
stable
security definer
set search_path = public, pg_temp
as '
select v.person_id from public.verify_caller(current_setting(''app.caller_token'', true)) v
';

alter function public.verify_caller(text) owner to caller_verifier;
alter function public.current_person() owner to caller_verifier;

-- New functions are executable by PUBLIC. verify_caller goes to the read role, which uses it
-- to resolve the caller in the same statement that sets the token; it is an oracle for
-- "is this token valid", which whoever holds the token can learn anyway. current_person
-- goes to the read role and to scope_definer, whose two functions call it.
revoke execute on function public.verify_caller(text) from public;
revoke execute on function public.current_person() from public;
grant execute on function public.verify_caller(text) to mcp_readonly;
grant execute on function public.current_person() to mcp_readonly, scope_definer;
