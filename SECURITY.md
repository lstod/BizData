# Security

The posture of this build, stated as what is enforced, what is not, and what would be first in a
client environment. Where something is a gap it is named as a gap rather than described in a way
that sounds like a control.

Nothing here is a claim about a client's data, because there is no client and no client data. That
is the first section.

## There is no real data, and that is load-bearing rather than convenient

Every client, engagement, person, invoice and time entry in this repository comes out of
`scripts/seed.py`, which composes names from word lists in `scripts/generator.py`. No real dataset
was ever loaded, so there is nothing to leak and no scrubbing step that could have been skipped.
The repository has been public since day one, which is what turns that from a preference into a
constraint the build had to hold.

**What tokenisation would look like, since a real deployment needs an answer.** The tools return
client and person names because a delivery review that says "engagement 12" and not "Meridian
Partners" is not usable. In a client environment the seam is `db/views/` and not the tools: names
resolve through a view, and a deployment that must not expose them swaps that view for one
returning a stable surrogate key, with the mapping held in a table the `mcp_readonly` role cannot
select from. The tool contract does not change, the workbook does not change, and the pack becomes
readable only by someone who can also open the mapping. That is a half-day of work and it is not
built here, because building it against synthetic names would prove nothing.

## What is actually enforced

**Read-only is a grant, not a promise the code makes.** The server could be rewritten tomorrow to
issue an `UPDATE` and it would still fail. Three layers, and the innermost is the one that counts:

1. The Lambda's IAM policy allows `GetSecretValue` on exactly one secret. It cannot read the
   cluster's master credential.
2. That secret belongs to `mcp_readonly`, a role holding `SELECT` and nothing else.
3. `scripts/bootstrap_aurora.py` connects as that role and attempts a write **on every run**:

```
insert refused         ERROR: permission denied for table clients; SQLState: 42501
create refused         ERROR: permission denied for schema public; Position: 14; SQLState: 42501
```

Generating that evidence as part of the bootstrap rather than going looking for it afterwards means
a future change that widens the grant fails the bootstrap instead of passing quietly.

`publish_pack` is the one write path in the build, and it writes to an S3 archive rather than to the
database. It reads no business data.

Step 12 is where that constraint was tested rather than restated. It called for a `run_ledger` table,
and building one would have meant a second database role, a second secret, a write path through
`server/db.py`, and an asterisk on the three layers above. The ledger is a per-period object in S3
instead — `runs/_periods/YYYY-MM.json` — which the server already had permission to write and to
read. **No IAM statement was widened and there is no `infra/` change in that step.** `s3:GetObject`
on `runs/*` has been granted since step 9, because HeadObject is authorised as GetObject and `head`
is how `publish_pack` verifies an artifact arrived before vouching for it.

The archive still has no `DeleteObject` and no `ListBucket`, and the second of those has a visible
cost that is worth paying. Without `ListBucket`, S3 answers a request for a key that does not exist
with `403 AccessDenied` rather than `404 NoSuchKey` — it will not confirm absence to a caller that
cannot enumerate. So `server/archive.py` reads both as "not there" for this one prefix, and the
narrower grant is kept over the cleaner error. `scripts/check_archive.py` proves that path against
the real bucket, through the deployed role, because no local backend can model it.

**The endpoint requires a Cognito access token, and the checks are specific.** `server/auth.py` is
about sixty lines because the MCP v2 SDK is already a resource server; what it adds is the claim
validation, and each check closes a hole that is invisible when it is missing:

| Check | What it stops |
| --- | --- |
| Signature against the pool JWKS | Without it every other claim is attacker-controlled |
| `iss` equals the configured issuer | A signature check alone accepts a correctly-signed token from **somebody else's** Cognito pool |
| `token_use == "access"` | Cognito signs ID tokens and access tokens with the same keys from the same pool. An ID token is not an API authorization |
| `client_id` in the accepted set | A correctly-signed token minted for a different app in the same pool is still refused |
| `exp`, `nbf` | Enforced by PyJWT during decode |

Scope enforcement (`bizdata/read`) runs through the SDK's own path, so an insufficient-scope refusal
comes back with the right status and the right `WWW-Authenticate` header rather than a hand-rolled
403.

`scripts/check_auth.py` asserts all of this against the live endpoint, 21 assertions, using a
second Cognito app client that can do `client_credentials` and nothing else. The connector's client
can only do `authorization_code`, so the test path and the demo path cannot be confused for one
another.

**Each caller sees only the engagements they are on, and Postgres enforces it rather than the
tools.** Two tables carry the mapping: `engagement_access` (person, engagement, and a role of
`lead`, `staff` or `service`) and `principal_map` (token subject to person, of kind `person` or
`service`). Both are derived from the generator's own staffing, as a synthetic stand-in for an HR
sync. Two service principals, `bizdata-checks` and `ceval-reviewer`, can see every engagement.
They have negative person ids and no `people` row.

- **Postgres decides who the caller is, from a signed token.** The server hands the database a
  short-lived token naming a subject, and a function the read role cannot see inside checks its
  signature before any policy uses it. With auth off (a laptop, the harnesses, Ceval) the server
  signs one with a local dev key for `BIZDATA_DEV_PRINCIPAL`. With auth on it signs nothing: it
  forwards a token minted in front of it, and only when that token's subject is the subject of the
  Cognito token it has just verified. `BIZDATA_DEV_PRINCIPAL` is then ignored and a warning says so.
  The next section is the detail. The caller is never a tool argument: no tool's input schema has a
  person, caller, principal, sub or user parameter, and `tests/test_tool_schemas.py` asserts it.
- **Every query runs in its own transaction.** `server/db.py` first runs one statement,
  `CALLER_SQL`, which sets `app.caller_token` with `set_config(…, true)` and resolves the caller
  from the value `set_config` returned. The order is fixed by that data dependency rather than by
  however Postgres evaluates a target list. Only then does it run the tool's SQL. The setting is
  transaction-local, so it cannot outlive the query it scopes. It also has to share a transaction
  with the query, because the Data API gives each call its own session. Deployed, that is four
  HTTPS calls per query where there was one: begin, the caller statement, the query, commit.
  Verifying the token added none of them. `list_engagements` with the portfolio block takes twelve.
- **Row-level security is forced on seven tables**: `engagements`, `time_entries`, `invoices`,
  `sow_line_items`, `engagement_access`, `clients` and `people`. Every policy is `to mcp_readonly`
  and compares against `(select current_person())`, which is null unless the token verifies. With
  no caller, a token that fails any check, or a subject `principal_map` does not know, every policy
  matches nothing and every read returns zero rows. Failing closed is the absence of a match rather
  than a branch someone has to remember to write.
- **All seven views are `security_invoker = true`**, so a view reads the caller's rows rather than
  its owner's. The option is set inside each `create or replace view`, so `seed.py --views-only`
  cannot strip it.
- **The server refuses to read as a superuser or a BYPASSRLS role.** Locally it connects as
  `mcp_readonly` through `BIZDATA_READ_DSN`. Either attribute skips every policy, so on both
  backends the caller statement that opens every query also reports the role's attributes, and
  the query is refused before its SQL is sent. Locally the role is checked on first connect as
  well. A misconfigured DSN or secret fails loudly instead of returning the firm.
- **`publish_pack` and `get_run_ledger` are firm-level.** They fingerprint and archive the whole
  period, and a partner's digest of their own slice would be recorded as the firm's. Both refuse
  any caller that is not a service principal, and the refusal is logged.

The proof is a pytest suite in `tests/`:

- With no caller, every table, view, function and read tool returns nothing.
- Setting `app.person_id` by hand, which is how a caller was chosen before this change, returns
  nothing either, at session or transaction level, because nothing reads it any more.
- A wrong tag, a tag from another key, an expired token, one dated more than five minutes ahead,
  an unknown, retired or not-yet-live key, an unknown subject, and every malformed shape each
  return nothing (`tests/test_caller_token.py`).
- The read role cannot select the key table, call pgcrypto, or execute any security-definer
  function other than the four named in this document (`tests/test_caller_keys.py`).
- `EXPLAIN` shows `current_person()` only inside InitPlans, on every scoped table
  (`tests/test_initplan.py`).
- Two partners see disjoint sets, each exactly their own `engagement_access` rows.
- On all seventeen fixture seeds, a leader's burn, financials and health rows match what
  `bizdata-checks` sees for the same engagements, and every read tool gives the same output for
  every principal as it did before the token existed (`docs/evidence/caller-token-parity.json`).

**Credentials are not in the repository, and that is asserted rather than trusted.**
`scripts/check_plugin.py` includes four assertions that no credential ships in the published plugin
manifest, one of which compares against the real client secret fetched from Terraform. The
`.mcp.json` manifest deliberately has no field for a client secret — secrets belong in the OS
keychain, not in a file people commit — which is why installing the connector takes one credential
supplied out of band.

**Network.** The Lambda is not in a VPC. It reaches Aurora over the RDS Data API, an HTTPS endpoint
authorised with IAM, so there is no subnet, no ENI, no security group and no NAT gateway. Aurora is
in a VPC because an Aurora cluster always is; that VPC has **no internet gateway at all**, and the
cluster's security group has no ingress rule and no egress rule. That is the correct configuration
rather than an unfinished one, because nothing connects to it over the network.

## Who the caller is, decided in Postgres

Scoping used to key on `app.person_id`, an ordinary setting the server wrote. Any session holding
the `mcp_readonly` credential could write the same setting and read as anyone. This section is
how the check moved into the database, and the section after it is the stronger version that is
written up but not built.

**The threat model.** In scope is someone who holds the `mcp_readonly` credential and no signing
key: a leaked DSN, the Secrets Manager secret, a copied environment file. They can open a session,
set any setting to any value, and call anything the role can call. They now read nothing from the
seven row-level-security tables, the seven views or the two definer functions, and nothing
through the read tools, whatever they set: `app.person_id` by hand, or any `app.caller_token`
that does not verify. What they can still read is what was readable with no caller before:
`principal_map`, which the caller statement needs in order to resolve anyone, and the scoring
tables, which hold weights rather than business data.

Out of scope is anyone who holds a signing key or controls something that mints with one: the
authorizer function described below and its role, the Secrets Manager secret holding the key,
anyone who can change the signer's code, and the database owner and the Aurora master, both of
which can read the key table. They can mint a token for any subject, and nothing in Postgres can
tell it from a real one. The change moves the trust from everyone holding the read password to
everyone holding a key. That is a much smaller set, and it is not an empty one.

**The token** is `v1.<kid>.<sub>.<exp>.<tag>`: a version, a key id, the subject, an expiry in Unix
seconds, and an HMAC-SHA256 tag over everything before it, base64url without padding, so always
43 characters. It is dotted text rather than a JWT so that a database function can take it apart with
`string_to_array` and no JSON parsing runs on every query. That only works if a dot is always a
separator, so `kid` and `sub` are restricted to `[A-Za-z0-9_-]`, and both the signer
(`server/signer.py`, standard library only) and Postgres refuse anything else.

**How Postgres checks it.** `verify_caller(token)` in `db/caller.sql` returns a person id and kind
only when every one of these holds:

- the token has five parts and the version is `v1`;
- its `kid` names a key that is live now, meaning `not_before` has passed and `not_after` has not;
- the tag recomputed with pgcrypto's `hmac()` matches;
- `exp` is after `statement_timestamp()` and no more than 300 seconds past it;
- the subject is in `principal_map`.

Any failure is a missing row, never an error that might say why. `current_person()` runs the same
check on `current_setting('app.caller_token', true)` and returns null when it fails, and a
comparison with null is never true, so every policy still fails closed by matching nothing.

**Why the read role cannot reach the key.** Three fences, each of which would hold on its own:

1. The key table, `caller_auth.caller_keys`, is in a schema of its own, and `mcp_readonly` has no
   `USAGE` on it. Not `public`, because `db/seeds/mcp_readonly.sql` grants `SELECT` on every table
   in `public` and sets default privileges there, so a key table in `public` would be readable the
   next time anyone ran that grant.
2. pgcrypto is installed in `caller_auth` too. Every full seed revokes `EXECUTE` on every function
   in that schema from `PUBLIC`, because extensions grant it on creation and an upgrade can add
   functions, then grants exactly `hmac()` and `digest()` back to one role. The read role cannot
   call `hmac()` at all.
3. That role is `caller_verifier`: `NOLOGIN`, neither superuser nor `BYPASSRLS`, and the only role
   besides the owner with any privilege in `caller_auth`. It owns the two verification functions
   and nothing else. Both are `SECURITY DEFINER` with `search_path` pinned to `public, pg_temp`,
   every `caller_auth` object schema-qualified, nothing returning `bytea`, and `EXECUTE` revoked
   from `PUBLIC`. `scope_definer` gets no access to the key: it already owns two functions that
   read whole tables, and handing it the key as well would widen what a bug in either of them
   exposes.

The read role can execute `verify_caller()`, because the caller statement calls it, so the
function is an oracle for "is this token valid". Whoever holds a token can learn that anyway by
running a query with it.

**Once per query, not once per row.** Every policy and both definer functions call
`(select current_person())`. The sub-select makes it an InitPlan, which the planner evaluates
once and then compares as a constant. A bare function call in a policy would run the HMAC once
per row, and the cost would scale with the table. Once per query is really once per policy
instance: policies nest (`engagements` reads `engagement_access`, `clients` reads `engagements`,
`people` reads `time_entries`), so one view query verifies the token several times. The count
for each timed tool is recorded with the timings and does not grow with the number of rows.

**What it adds to a query.** The change adds no Data API calls. A query is still begin, the
caller statement, the query and commit. So on Aurora the added cost per query, compared with
before the token, is the verification time and nothing else:

```
added per query   = one verification in the caller statement
                  + one verification per current_person() InitPlan in the query
scoped − unscoped = 3 Data API round trips (begin, caller statement, commit)
                  + the verifications above
```

No Data API latency figure appears here, because none was measured: there were no AWS credentials
for this work. The verification time was measured on local Postgres 16.10, `main` against this
change, interleaved, with load averages recorded (`docs/evidence/caller-token-timing.json`):

The run was on an Apple M2 with 8 cores, with Postgres in Docker on the same machine, at seed 42.
It ran on 2026-12-11 against `main` at `cbfdde2`. The partner was `person-1` and the service caller
`ceval-reviewer`. There were two rounds of main and branch blocks, each a fresh process with its own
warm-up. The one-minute load average was 2.69 before the run and stayed between 2.6 and 3.9 at the
start and end of every block, so no block had to be repeated. Figures are medians, with p95 in
brackets, in microseconds unless marked.

| What | Caller | main | this change | added |
|---|---|---|---|---|
| One verification, server-side, per call (30 samples per arm, each the mean of 20,000 calls) | partner | 0.1 (0.1) | 13.3 (14.1) | +13.2 |
| | service | 0.1 (0.1) | 13.0 (13.5) | +12.9 |
| Caller statement (one round trip) | partner | 184 (231) | 204 (251) | +20 |
| | service | 178 (213) | 200 (244) | +22 |
| A scoped query on `engagements` (one round trip) | partner | 165 (205) | 193 (238) | +28 |
| | service | 172 (206) | 202 (243) | +30 |
| All four steps: begin, caller, query, commit | partner | 571 (688) | 597 (734) | +26 |
| | service | 567 (648) | 597 (723) | +30 |
| `count(*), sum(hours)` over every readable time entry | partner | 2,448 (2,587) | 2,404 (2,547) | −45 |
| | service | 4,827 (5,151) | 4,781 (4,992) | −46 |

On `main` the "verification" is just reading a setting, so 0.1 µs. Here it is an HMAC check of
13 µs. The time-entry query reads up to 40,000 rows and is no slower. If verification ran once
per row, it would add about half a second.

The functions are PL/pgSQL. The first build used plain SQL functions. A `SECURITY DEFINER` SQL
function is never inlined, and Postgres 16 plans its body again on every call. In the same
rolled-back test, with 1,000 timed calls each, the SQL version cost 94.9 µs per call (p95 98.4)
and the shipped PL/pgSQL version 13.7 µs (p95 15.0), after 50 warm-up calls. That 13.7 µs is the
per-call figure from 1,000 timed calls. It agrees with the 30 interleaved samples in the table.
PL/pgSQL keeps its plans for the session. The figures are from warm connections. A new
connection pays once to compile the functions.

Each per-call sample is the time with the function minus the time without it, divided by the
number of rows. A negative difference is recorded as 0, and the raw samples were not kept. The
SQL version's minimum of 0.0 is at least one such sample out of 1,000. Its maximum, 825.8 µs, is also a
single sample. Recording a negative as 0 keeps it the smallest value, so the median and p95
are unaffected.

Per tool, the cost is the per-call figure times the number of `current_person()` calls each tool
makes. Those counts are recorded with the timings and are the same on two seeds of different
sizes:

| Tool | Calls per tool call, partner / service | Derived verification time |
|---|---|---|
| `list_engagements` (3 queries) | 79 / 74 | about 1.0 ms |
| `get_engagement_burn` (1 query) | 21 / 20 | about 0.3 ms |
| `get_time_summary` (3 queries) | 11 / 10 | about 0.15 ms |
| `get_financials` (1 query) | 24 / 23 | about 0.3 ms |

Timed whole, in process, the four tools changed by these amounts:
- `get_engagement_burn`, `get_financials` and `get_time_summary`: between +0.9 and +2.7 ms on
  baselines of 60 to 81 ms.
- `list_engagements` as the partner: −1.6 ms.
- `list_engagements` as the service caller: −65 ms on a baseline of 494 ms. A second
  interleaved run, of the tools only, reproduced it at −64.7 ms.

Those figures mix verification with differences in query plan. The −65 ms is one query:
`list_engagements_portfolio_clients` takes 160 ms on `main` and 88 ms here. On `main` the
planner estimates through the `current_setting` expression and picks a nested loop. That loop
reruns a 24,823-row merge join over `time_entries` 18 times. Here the caller arrives as an
InitPlan parameter and the planner picks hash aggregates instead. That is a planning
side-effect, not free verification, and it could go the other way on other data. The derived
column above is the cost of verification itself.

**Replay.** A captured token is valid until its `exp`: 60 seconds by default, and never more than
five minutes, because Postgres refuses an `exp` more than 300 seconds ahead whatever minted it.
Within that window anyone who has the token can replay it as its subject. That is accepted for
three reasons. One-time-use tokens would need a write on every read, recording each token as
spent, and the read role is read-only by grant, which is the property the rest of this document
leans on. The token never leaves the request path: it goes from API Gateway to the function inside
the invocation, and from the function to the Data API over HTTPS. The server never logs it (request
and tool-call lines carry the resolved person id and kind, never the token or the `sub`), and the
API's access-log format in `infra/main/api.tf` records no request headers. And the people who could
see a token in flight are, in practice, those holding the server's Lambda role. They can replay a
token they see within its window, and that is a residual risk below.

The window is also why the server's timeout matters. The function times out at 30 seconds
(`infra/main/lambda.tf`) and the API integration at 29 (`infra/main/api.tf`), both inside the
token's 60, so every query in a request starts while the token is still valid. Raise the function
timeout past the token's life and queries late in a long request would see an expired token and
quietly return nothing, rather than fail.

**The tag comparison is constant-time where it matters.** A text `=` stops at the first byte that
differs, so in principle its timing tells an attacker how much of a forged tag was right.
`verify_caller()` therefore compares the SHA-256 digest of the given tag with the SHA-256 digest of
the expected one. An early exit then depends on where two digests differ, which the attacker cannot
steer byte by byte, so the timing leaks nothing usable. It costs two SHA-256s of 43 bytes. Plain `=`
would not have been practically exploitable at this threat level either. The attacker holds read
credentials and works over the network through the Data API, where per-call jitter is many orders
of magnitude larger than a one-byte difference in a comparison measured in nanoseconds, and every
forged body expires within five minutes, so the attacker cannot keep collecting samples against
the same target. The digest comparison is there because it is cheap, not because the plain
comparison was a practical hole.

**Keys and rotation.** Keys are looked up by `kid`, and any number can be live at once. Rotation is:
insert the new key, move the signer to it, then give the old key a `not_after` at least five
minutes later, the longest any token it signed can live. `tests/test_caller_token.py` shows two live
keys both verifying, then one retired and only the other's tokens still verifying. The key table and
its schema survive every reseed: `db/caller.sql` creates them `if not exists`, `db/schema.sql` never
touches `caller_auth`, and no seed deletes a key. So reseeding a deployed database does not wipe a
production key.

**The dev key** is a fixed 32-byte constant in `server/signer.py` under `kid` `dev`, defined there
and nowhere else, like the compose and `mcp_readonly` passwords. The local seed writes it into
`caller_keys`. The aws seed never does (`tests/test_seed_dev_key.py`), so a dev-signed token
verifies against nothing deployed. `dev_token()` also refuses outright with `BIZDATA_AUTH` on,
because a deployed server that minted for itself would make the token exactly as forgeable as the
setting it replaced.

## With auth on: an authorizer that mints, written up and not built

With auth on, the deployed server must not hold the key. Its role already reads the
`mcp_readonly` secret, and a role holding both the read credential and the key would put the
in-scope attacker and the out-of-scope one in the same place. So the token is minted in front of
the server, by a function with its own role, and the server only forwards it. Nothing below is
built or deployed. The AWS documentation cited was checked on 2026-12-11.

**The authorizer** is an HTTP API Lambda authorizer of type `REQUEST`, with payload format 2.0,
simple responses on, no identity source and result caching off. Each of those choices is there for
a reason:

- **No identity source.** Identity sources are optional for a `REQUEST` authorizer. When they are
  set and missing from a request, API Gateway returns 401 itself without invoking the function
  ([CreateAuthorizer reference](https://docs.aws.amazon.com/apigatewayv2/latest/api-reference/apis-apiid-authorizers.html);
  [HTTP API Lambda authorizers](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-lambda-authorizer.html),
  "Identity sources"). That bare 401 is exactly what `infra/main/api.tf` lines 21-27 avoid.
- **Caching off.** Caching needs at least one identity source and uses them as the cache key, and
  `authorizerResultTtlInSeconds = 0` disables it (same two pages, "Caching authorizer responses"
  and `authorizerResultTtlInSeconds`). A cached result would also reuse one token across requests
  until the cache expired.
- **So it runs on every request.** That is inferred from the two points above: with no identity
  source nothing short-circuits the call, and with caching off there is no cached result to use
  instead. Neither page says "invoked on every request" in so many words.
- **Simple responses** return `isAuthorized` and an optional `context` map, and a value in that map
  is available as `$context.authorizer.<key>`
  ([HTTP API Lambda authorizers](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-lambda-authorizer.html),
  "Lambda function response for format 2.0";
  [HTTP API context variables](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-logging-variables.html),
  `$context.authorizer.property`).

**It never denies.** For a valid Cognito access token, checked the same way as `server/auth.py`
(signature against the pool's JWKS, `iss`, `token_use == "access"`, `client_id` in the accepted set,
`exp` and `nbf`), it returns `isAuthorized: true` with `context.caller_token` minted for the token's
`sub` from the key in Secrets Manager. For anything else, including no token, it returns
`isAuthorized: true` with `caller_token` set to the empty string. A deny would make API Gateway
answer in the server's place, and the server's `RequireAuthMiddleware` would never write the
`WWW-Authenticate: Bearer resource_metadata=…` header an MCP client discovers the authorization server
from. That is the reason `infra/main/api.tf` has no authorizer today, and it still holds. The
authorizer only attaches a token, and the server still does all the accepting and refusing. It mints
for the subject of any valid token from an accepted client, keeps no list of its own, and leaves
`principal_map` to decide what that subject can see.

**Getting the token to the server.** The integration gets a request parameter mapping
`overwrite:header.x-bizdata-caller-token` with the value `$context.authorizer.caller_token`. The
documentation supports each part separately:

- HTTP API parameter mapping supports `append|overwrite|remove:header.<name>` keys with context
  variables as values
  ([parameter mapping](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-parameter-mapping.html)).
- For an HTTP API integration with no `integrationSubtype`, which is what the Lambda proxy
  integration in `infra/main/api.tf` is, `requestParameters` take that form
  ([CreateIntegration reference](https://docs.aws.amazon.com/apigatewayv2/latest/api-reference/apis-apiid-integrations.html),
  `requestParameters`).
- `x-bizdata-caller-token` is not among the reserved headers that cannot be mapped (`x-amz-*`,
  `x-amzn-*`, `Authorization` and others; same parameter mapping page).

The parameter mapping page's examples are all `HTTP_PROXY` integrations. That the mapping applies
to a Lambda proxy integration rests on the API reference's wording rather than on an example, and is
**unverified** until deployed.

**What overwrite does to a client's own copy is unverified, and it is not load-bearing.** The
intent is that a client-sent `x-bizdata-caller-token` is replaced. The page gives the key syntax but
does not define `overwrite`'s behaviour, for example with a header sent twice. Security does not
rest on it. A client never sees a minted token, so anything it sends is a forgery that must still
verify against a live key and still match the `sub` of the client's own verified Cognito token.
Overwrite is a second fence around the binding, not the only one.

**What API Gateway does with an empty value is unverified.** When the authorizer returns
`caller_token: ""`, API Gateway might send the header empty, leave it out, or fail the request. The
documentation checked does not say which. The first two both mean no caller: the server answers
its own 401 when there is no Cognito token, and returns nothing to a valid Cognito token with no
forwarded token. The third would turn every unauthenticated request into an API Gateway error and
break discovery exactly as a deny would. If a deploy test shows that, the authorizer should send a
fixed placeholder such as `none` instead of the empty string. A placeholder fails to parse in
`verify_caller()` and in the server's `sub` comparison, so nothing else changes.

**The server's side, with auth on.** The server reads the token only from `x-bizdata-caller-token`,
captured per request into a context variable of its own, never into the caller record that log
lines are built from. It uses the token only when the token's `sub` equals the `sub` of the Cognito
token the server has just verified, and otherwise binds an empty token, which reads nothing. It
never mints. Binding the database token to the JWT the server already checks means a token lifted
from one request is useless on a request carrying anybody else's JWT. Locally, with auth on and no
API Gateway, a client can send the header itself, but it still needs a valid, unexpired token
signed with a live key for its own `sub`.

**Deploy prerequisites.** None of these exist, and nothing is redeployed by this change:

1. The authorizer function, attached to the `$default` route as a `CUSTOM` authorizer. Its role is
   allowed `GetSecretValue` on the key's secret and nothing else. The server's role must not gain
   that permission.
2. The key: at least 32 random bytes in Secrets Manager, and the same bytes in
   `caller_auth.caller_keys` under a `kid`, inserted by a deploy step as the owner. `seed.py` never
   does this; it writes only the dev key and only locally. `scripts/bootstrap_aurora.py` is
   unchanged.
3. The parameter mapping on the integration, then a deploy test of the two unverified behaviours
   above: the empty value, and a client-sent copy of the header.
4. pgcrypto in `caller_auth` on Aurora. Aurora PostgreSQL 16.10, the deployed engine version, lists
   pgcrypto 1.3
   ([Aurora PostgreSQL extensions](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraPostgreSQLReleaseNotes/AuroraPostgreSQL.Extensions.html)).
   The aws seed runs as the master, which holds `rds_superuser`, and `rds_superuser` can add any
   extension available on Aurora
   ([the rds_superuser role](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Appendix.PostgreSQL.CommonDBATasks.Roles.rds_superuser.html)).
   PostgreSQL also marks pgcrypto as trusted, installable with `CREATE` on the database
   ([pgcrypto](https://www.postgresql.org/docs/16/pgcrypto.html)). None of this, nor the revoke from
   `PUBLIC` on the installed functions, has run on Aurora.
5. The `caller_verifier` role, created by `seed.py` and granted to the master as `scope_definer` is.
   This has not run on Aurora either.
6. Mapping the Cognito machine client in `principal_map` as `kind = 'service'`. A machine-to-machine
   access token's `sub` is the client id of the app client that requested it
   ([the access token](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-the-access-token.html),
   "Machine-to-machine access token payload"). Without that mapping, `scripts/check_auth.py`'s
   `publish_pack` call is refused. Real users need their `sub` mapped as persons, which was already
   the first item in a client environment.

## The stronger end state: Postgres verifies the Cognito token itself

Written up, not built. The HMAC design still has a shared secret. The authorizer and the database
both hold it, and whoever has it can be anyone. If Postgres verified Cognito's own RS256 access
token, the database would hold only Cognito's public keys, and nothing outside Cognito could mint a
token it accepts. The server would set the access token itself as the caller token, and the
authorizer would not be needed. Sources were checked on 2026-12-11.

**Keys and rotation.** Cognito signs access tokens with RS256 and 2048-bit RSA keys, and publishes
the public halves at `https://cognito-idp.<region>.amazonaws.com/<userPoolId>/.well-known/jwks.json`.
Access tokens and ID tokens are signed with different keys. Cognito may rotate keys, and its advice
is to cache them by `kid` and refresh on a `kid` you have not seen
([Verifying JSON web tokens](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-tokens-verifying-a-jwt.html);
[the access token](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-the-access-token.html)).
Postgres cannot fetch HTTPS by itself, so the keys would be loaded into a table by a scheduled job,
matched by `kid`, with both keys live during a rotation. On Aurora that job could live outside the
database (a scheduled function writing through the Data API) or inside it: Aurora PostgreSQL 16.10
lists `pg_cron` 1.6.5 and `aws_lambda` 2.0
([Aurora PostgreSQL extensions](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraPostgreSQLReleaseNotes/AuroraPostgreSQL.Extensions.html)).
Either way the key table needs a writer that runs on a schedule. The HMAC design writes its key once,
in a deploy step. A key Cognito rotates in before the job runs fails closed: the `kid` is unknown,
every query reads nothing until the next load. That is an outage, not a breach.

**Which extensions could verify an RSA signature, and whether Aurora has them.** Each was checked
against Aurora PostgreSQL 16.10 in the
[Aurora PostgreSQL extensions](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraPostgreSQLReleaseNotes/AuroraPostgreSQL.Extensions.html)
release notes on 2026-12-11.

- **pgcrypto: on Aurora (1.3), cannot do it.** It provides digests, HMAC, password hashing, and
  PGP and raw encryption. Its PGP code lists "No support for signing" among its limitations
  ([pgcrypto](https://www.postgresql.org/docs/16/pgcrypto.html)). It would still supply the SHA-256
  through `digest()`.
- **pgjwt: not on Aurora, and HMAC only anyway.** It signs and verifies HS256, HS384 and HS512 on
  top of pgcrypto, and lists public-key algorithms as a to-do "when pgcrypto gets *_verify()
  functions" ([pgjwt README](https://github.com/michelp/pgjwt)). Being plain SQL, it could be
  packaged through pg_tle, but it would still be HMAC.
- **plv8: on Aurora (3.1.10), the most practical candidate.** JavaScript on V8, a trusted language.
  I found no built-in crypto API documented for plv8, though that absence is **unverified**. RSA
  verification would mean a JavaScript implementation stored in the database and loaded at start,
  which is the route plv8's maintainers suggest for crypto libraries
  ([plv8 issue #159](https://github.com/plv8/plv8/issues/159)). With the usual public exponent of
  65537 (`AQAB`, as in Cognito's sample JWKS), the arithmetic is small; getting the PKCS#1 v1.5
  padding check exactly right is the risk.
- **pg_tle: on Aurora (1.4.0), a package format rather than an implementation.** Trusted Language
  Extensions let a function ship as a versioned extension without file system access, in JavaScript,
  Perl, Tcl, PL/pgSQL or SQL
  ([Trusted Language Extensions on Aurora](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/PostgreSQL_trusted_language_extension.html)).
  It would carry a plv8 or PL/pgSQL verifier and leave the cryptography to that.
- **PL/pgSQL with `numeric`: always there, needs no new extension.** `numeric` is arbitrary precision,
  so `signature ^ 65537 mod n` can be computed by square-and-multiply and compared against the full
  expected PKCS#1 v1.5 encoding of a pgcrypto `digest()`. This is hand-rolled cryptography, and it
  was not tried here.
- **plperl: on Aurora (1.0), little help.** Trusted PL/Perl disables `require` and `use` of external
  modules ([trusted PL/Perl](https://www.postgresql.org/docs/16/plperl-trusted.html)), so an RSA
  module cannot be loaded, and it falls back to hand-rolled arithmetic as in PL/pgSQL.
- **PL/Rust: not on Aurora.** It is documented for RDS for PostgreSQL 13.12 to 17 only, and RDS drops
  it from PostgreSQL 18
  ([PL/Rust on RDS](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/PostgreSQL.Concepts.General.Using.PL_Rust.html)).
  It is absent from every Aurora table.
- **plpython3u: not on Aurora.** It is untrusted and absent from Aurora's tables. The same release
  notes record `plperlu` and `pltclu` being dropped because they are untrusted language extensions.
- **pgsodium: not on Aurora, and the wrong algorithm.** libsodium's public-key signatures are Ed25519
  ([libsodium signatures](https://doc.libsodium.org/public-key_cryptography/public-key_signatures);
  [pgsodium](https://github.com/michelp/pgsodium)), so it could not verify Cognito's RS256 tokens
  even where it is installed.

**The replay window gets much longer.** The Cognito access token itself would become the database
credential, valid until its own `exp`. That is configurable per app client from 5 minutes to 1 day,
and one hour by default
([the access token](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-the-access-token.html);
[CreateUserPoolClient](https://docs.aws.amazon.com/cognito-user-identity-pools/latest/APIReference/API_CreateUserPoolClient.html),
`AccessTokenValidity`). This build sets 60 minutes (`infra/main/cognito.tf`). Against the HMAC
token's 60 seconds, capped at 300, a captured token would replay for an hour instead of a minute,
and it is also a credential for the API itself, not only for the database. Offline verification
cannot see a revocation either: a revoked token still verifies until it expires
([Verifying JSON web tokens](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-tokens-verifying-a-jwt.html),
"Verify the claims"). Setting the access token to 5 minutes narrows the window, and Cognito notes
that managed login's own cookies last an hour regardless.

**What it would cost.**

- **An extension to maintain.** That means plv8, or a pg_tle package, or hand-rolled RSA in
  PL/pgSQL. Reviewing and upgrading cryptographic code becomes this repository's job. Aurora's
  release notes also say AWS may end support for an extension with twelve months' notice, or less
  for security issues.
- **RSA-2048 verification time on every query.** It runs once per policy InitPlan, several times per
  view query, plus JSON parsing of the header and payload each time. It was not measured here. I
  found no published figure with a source for plv8 or PL/pgSQL, so it is unmeasured. Figures for
  native libraries would not transfer to either.
- **The key-loading job** and its writer role, on a schedule, beside a read path whose read-only
  status is otherwise a grant.

**Conclusion.** The RS256 end state removes the shared secret, which is the one thing the HMAC
design cannot remove, and that is a real gain against an attacker who reaches the signer. The cost
falls on the other two sides. Replay grows from a minute to an hour, and revocation still cannot be
seen. The trusted path then depends on cryptographic code this repository would own, running in a
JavaScript extension or in hand-written arithmetic, several times per query. None of the extensions checked
here verifies RSA signatures as such on Aurora PostgreSQL 16.10; plv8 is the realistic host. For a
read-only reporting service whose in-scope attacker holds a leaked read credential, the HMAC token
closes the hole the reviewer named at a measured cost and keeps the replay window at a minute. RS256
in the database is the step to take if a client's threat model puts the signer itself in scope, and
not before a timing of RSA verification in plv8 on Aurora says what it costs.

## "Disconnect" does not revoke

This one is measured, not read, and it is the finding most worth a security reviewer's attention
because it is a gap between what a control is *named* and what it *does*.

Disconnecting the connector in Cowork and reconnecting from the plugin alone **reconnected with
nothing entered**, and also **retained the "always allow" tool permissions** set before the
disconnect. The second half is what makes the first half readable: per-tool permissions are
connector-scoped user state, so a Disconnect that preserves them preserved the stored OAuth
credential too.

The protocol closes it independently of any reading of the UI. Both remaining possibilities —
a fresh authorization or a token refresh — require client authentication, measured against Cognito
with everything else held constant:

```
refresh, no secret         400  {"error":"invalid_client","error_description":"invalid_client_secret"}
refresh, secret via Basic  400  {"error":"invalid_grant"}
```

Access tokens last 60 minutes, so a connector still working an hour later is one that can mint new
tokens, and minting requires the secret whichever grant is used. Cowork holds it, and held it
through the Disconnect.

**So a user who disconnects a connector intending to withdraw its access has not withdrawn it, and
nothing in the interface says so.** On this build, revocation means rotating the Cognito app client
— a Terraform change, not a UI action. Anyone treating Disconnect as an off-boarding step should
know that it is not one. Evidence: `docs/evidence/step-10-cowork-run.txt` §2a.

## What is not enforced, worst first

**Scoping is built, but nobody real is mapped, and the deployed endpoint predates it.**
`principal_map` holds synthetic `person-<id>` subjects and the two service principals. It holds no
Cognito user, and not the machine client `scripts/check_auth.py` uses. An unknown subject fails
closed, so a server redeployed from this code returns nothing to every real caller until a mapping
exists. With auth on it also returns nothing until the authorizer above is deployed, because
without a forwarded token there is no caller. The mapping and the authorizer are deploy
prerequisites, and so is an HR sync to replace the generator-derived `engagement_access`. Cowork's connector form already offers **"Individual
sign-in — each member signs in to connect"**, so the client half exists. The deployed function has
not been redeployed since this change. Until it is, the live endpoint is the unscoped build: one
app client, one role, and the whole portfolio for any authenticated caller.

**Whoever holds a signing key can be anyone.** The read password no longer chooses the caller;
a key does. The authorizer's role, the Secrets Manager secret, the database owner and the Aurora
master can all mint a token or read a key, and a token they mint cannot be told from a real one.
That is the threat model's out-of-scope line, repeated here because it is the residual that
matters most. `principal_map` is still readable by the read role with no caller, because the
caller statement needs it, so the list of subjects and person ids is not secret from that role.
Knowing a subject no longer helps, because it does not let anyone sign for one.

**Scoped queries cannot run in parallel.** `verify_caller()` and `current_person()` are left
at Postgres's default, `PARALLEL UNSAFE`. Every policy, view and definer function calls them, so
every query that touches a scoped table is planned serially. At fixture size that costs nothing
measurable: the 40,000-row time-entry query above is no slower than on `main`. At production row
counts it could cost more than the 13 µs a verification takes. The likely fix is `PARALLEL
RESTRICTED`, because InitPlans run in the leader process. It was not made here because every
timing and parity figure above was taken with the functions as they are, and a change would ship
plans nobody had timed. Making it means timing again, main against branch, on a quiet machine.

**A clock gap between signer and database fails silently.** `exp` must fall within five minutes
after Postgres's `statement_timestamp()`, so a signer whose clock disagrees with the database by more
than that, either way, produces tokens that verify as nobody. That fails closed, but nothing logs
why. It happened once in this work. The laptop slept, and the Docker VM's clock lagged the host's
after waking. Four seeds of one harness run then saw no rows until the clocks agreed again. On
AWS the authorizer and Aurora both keep NTP time. Locally, check the VM's clock first when every
caller suddenly reads nothing.

**A holder of the server's Lambda role can replay tokens it sees.** The server receives the
forwarded token on every request. Whoever holds its role, or can read its memory, can replay a
token as its subject until the token expires, 60 seconds by default and five minutes at most.
They cannot mint one, and the role still cannot read the key.

**Service principals share the token subjects' namespace, and the authorizer does not refuse
them.** `bizdata-checks` and `ceval-reviewer` sit in `principal_map` beside token subjects, so a
valid Cognito token whose `sub` were literally `bizdata-checks` would get a token minted for it
and resolve firm-wide. Refusing service subjects would break the one deployed service caller: the
`client_credentials` machine client, whose `sub` is its own client id, has to resolve as a service
for `scripts/check_auth.py`'s `publish_pack` call, so it is mapped deliberately. The risk is low
because Cognito assigns every `sub`. A user's is a UUID-style identifier the user does not choose,
and a machine client's is its client id, which Cognito also generates, so nobody can arrange for
one to equal a service principal's name. Cognito warns that `sub` does not conform to a specific
UUID format and should not be validated strictly
([the access token](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-the-access-token.html),
checked 2026-12-11). So the argument rests on Cognito choosing the value, not on its shape. One
consequence: a `sub` with a character outside `[A-Za-z0-9_-]` could not be minted for, and that
caller would read nothing, which fails closed. A real deployment should still give service names
a prefix no issuer can mint.

**Two behaviours of the deployed path are unverified.** These are what API Gateway does when the
authorizer's `caller_token` is empty, and whether an `overwrite` mapping replaces every
client-sent copy of the header. Neither is stated in the documentation checked. The section on the
authorizer gives the fallback for the first and explains why the second is not load-bearing. Both
are deploy tests, not assumptions.

**The dev key is in a public repository.** Anyone with the repository can mint a token for any
subject, but it verifies only against a database whose `caller_keys` holds the dev key, which is
a local seed and nothing else. That is the same standing as the committed compose password. If
`kid` `dev` were ever inserted into a deployed key table, every token would be forgeable, which is
why the aws seed never writes it, a test asserts that, and `dev_token()` refuses with auth on.

**Some figures cross engagement lines on purpose.** A per-engagement figure must not depend on who
asks. Two inputs are cross-engagement by definition:

- The run rate excludes weeks under the firm-wide 60% coverage floor.
- DSO compares a client's payment against every paid invoice it has.

Scoping either one changed partners' burn, financials and health rows when it was measured. So
each is served by a `security definer` function owned by `scope_definer`, a NOLOGIN role that is
neither superuser nor BYPASSRLS. Both functions fail closed with no caller. What each one shows:

- `firm_coverage_weeks()` shows every partner the firm's weekly filing counts. It returns counts
  only, with no engagement or person ids.
- `client_payment_days()` shows paid dates and days-to-pay, with no amounts, for invoices at any
  client the caller shares. That includes invoices on engagements another partner leads.

The `people` policy has a similar edge: a partner sees the cost and bill rates of everyone who
filed time on their engagements, because those are the rows the views join to.

**Audit logging records who, as the database resolved it.** The tool-call line and the HTTP request
line now carry `caller_person_id` and `caller_kind`. They record what `principal_map` resolved, not
what the client claimed. They never carry the Cognito token or the caller token, and never the `sub`, which is a stable
personal identifier; the person id says enough. Three gaps remain:

- A request that never reaches a query, such as a 401 or a `tools/list`, logs both fields as null.
- Turning a person id back into a human needs `principal_map` and `people`.
- `engagement_access` is not versioned. "Who ran this" is answerable; "what were they entitled to
  see at the time" is answerable only as of today.

**Two tools are firm-level, so a single partner cannot run the review end to end.**
`get_run_ledger` and `publish_pack` refuse anyone but a service principal. A partner can triage and
examine their own engagements, but cannot open or close a run. The portfolio block in
`list_engagements` is scoped too: a partner's totals and blended margin are over the engagements
they can see, not the firm's, and the tool's description says so.

**Access is not time-bounded.** `engagement_access` ignores assignment dates, so someone staffed on
an engagement for a month can see it for its whole life.

**Owner reads have no caller, and get silently different figures.** The superuser skips row-level
security on tables, but the two definer functions still fail closed without a valid caller token.
So `psql` as the owner with no caller sees no coverage weeks and no DSO, and nothing errors.
`scripts/sweep.sh` and `scripts/ceiling_report.sh` set
`PGOPTIONS="-c app.caller_token=$(.venv/bin/python scripts/caller_token.py bizdata-checks)"`, a
dev-signed token for the service principal, minted per `psql` call, and anyone running
`db/checks/` by hand needs the same. Per call, because a check that ran past the token's 60 seconds would see the
definer figures go empty partway through.

**Aurora is proved only against a fake.** There were no AWS credentials for this work:

- The Data API transaction sequence is tested against a fake `rds-data` client
  (`tests/test_dataapi_txn.py`).
- FORCE, `security_invoker` and the definer functions are documented to behave on Aurora
  PostgreSQL 16 as they do on community Postgres 16, but nobody has observed them there.
- On the aws backend, `seed.py` grants `scope_definer` and `caller_verifier` to the master role and
  `CREATE` on `public` to both, and installs pgcrypto in `caller_auth` as the master. None of it
  has run.
- An Aurora master without BYPASSRLS would read zero rows through the owner-DSN reads.
- `scripts/demo_late_entries.py --backend aws` reads and inserts as the Aurora master. Under
  FORCE row-level security with no owner policy, a master without BYPASSRLS would get zero rows
  and denied inserts. This is untested.

**Retention and residency are set but not designed.** Both CloudWatch log groups are at 30-day
retention and the archive bucket carries a lifecycle rule; neither has been reconciled against any
real retention policy, and everything sits in `us-west-2`. In a client environment both are
questions with answers before the first deployment, not after.

**There is no rate limiting beyond the API Gateway throttle** (20 burst / 10 sustained), no WAF,
and no alerting on authentication failures. The throttle is a cost control that happens to be a
crude availability control, and calling it a security measure would be overstating it.

## The egress reality

Worth stating plainly because it is the first thing a client's security team will raise, and
because the answer is not "it's fine."

**Anthropic's cloud is the caller.** The Skills run in a sandbox operated by Anthropic, and the tool
calls originate from Anthropic's infrastructure and arrive at this endpoint over the public
internet. That is not an incidental deployment detail — it is why a laptop cannot be a connector at
all, which this build established the hard way at step 4. A client engagement therefore starts with
an allowlisting conversation rather than ending with one: which egress is permitted, what the
endpoint's exposure is, and whether the data may leave the client's network boundary in the first
place.

For an organisation that answers no to the last one, the honest response is that this architecture
does not fit and a different shape does — the model inside their boundary, or the aggregation layer
inside it with only aggregates crossing. What does help is that this design already returns
aggregates rather than rows: on a full run against the demo period, 40,000 time entries stay in the
database and **113 aggregated rows** cross the boundary — 18 engagement rows, 75 weekly summary
rows, and detail for the 10 engagements a rule selected. That reduces the exposure and does not
eliminate it, and the difference between those two claims is the conversation.

The sandbox's outbound access is also narrower than it looks. It can make an HTTPS `PUT` to a
presigned S3 URL, which is how the archive works, and it **cannot** put a binary file into Google
Drive, whose surface takes content inline as text. Distribution from the archive is currently
manual for that reason.

## What would be first in a client environment

In order, and the order is the argument:

1. **A real principal mapping, and the authorizer that mints caller tokens.** That means Cognito
   subjects in `principal_map`, the machine client mapped as a service, the authorizer and its key
   deployed as listed above, and an HR sync, with assignment dates, behind `engagement_access`. The scoping underneath is built and fails
   closed; without the mapping it serves nobody, which is the safe way round but is not a
   service. Everything else is smaller than this.
2. **A versioned access history**, so the person id the audit log now records can be answered
   with what that person was entitled to see at the time, and not only what they can see today.
3. **Tokenisation of names at the view layer**, if the client's classification requires it.
4. **A network posture agreed in writing** before anything is deployed — allowlisting, egress, and
   where the data is permitted to be.
5. **Alerting on authentication failures**, and a documented rotation procedure for the Cognito app
   client, since rotation is currently the only real revocation path.

Secrets are already in Secrets Manager (`bizdata/mcp-readonly`, plus the RDS-managed master), so
that is not on this list. Neither are VPC endpoints, which would matter if the Lambda were in a VPC
and it is not — if a client requires private connectivity, the Lambda moves into the VPC and gains
endpoints for Secrets Manager and the Data API, and that is a networking change with a NAT gateway
or endpoint bill attached rather than a code change.

## Reporting something

This is a portfolio build with synthetic data and no users. If you find something wrong with it,
open an issue on the repository — there is nothing here that warrants a private disclosure channel,
and saying so is more honest than publishing a security address that goes to a personal inbox.
