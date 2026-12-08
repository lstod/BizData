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

- **The caller comes from the verified token's `sub`**, or from `BIZDATA_DEV_PRINCIPAL` when auth
  is off. With auth on, that variable is ignored and a warning says so. The caller is never a tool
  argument: no tool's input schema has a person, caller, principal, sub or user parameter, and
  `tests/test_tool_schemas.py` asserts it.
- **Every query runs in its own transaction.** `server/db.py` first runs
  `set_config('app.person_id', …, true)`, resolving the subject through `principal_map` in the same
  statement, and only then runs the tool's SQL. The setting is transaction-local, so it cannot
  outlive the query it scopes. It also has to share a transaction with the query, because the Data
  API gives each call its own session. Deployed, that is four HTTPS calls per query where there
  was one: begin, `set_config`, the query, commit. `list_engagements` with the portfolio block
  takes twelve.
- **Row-level security is forced on seven tables**: `engagements`, `time_entries`, `invoices`,
  `sow_line_items`, `engagement_access`, `clients` and `people`. Every policy is `to mcp_readonly`.
  With no caller, or a subject `principal_map` does not know, `app.person_id` is empty, every
  policy matches nothing, and every read returns zero rows. Failing closed is the absence of a
  match rather than a branch someone has to remember to write.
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
- Two partners see disjoint sets, each exactly their own `engagement_access` rows.
- On all seventeen fixture seeds, a leader's burn, financials and health rows match what
  `bizdata-checks` sees for the same engagements.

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
exists. That mapping is a deploy prerequisite, and so is an HR sync to replace the
generator-derived `engagement_access`. Cowork's connector form already offers **"Individual
sign-in — each member signs in to connect"**, so the client half exists. The deployed function has
not been redeployed since this change. Until it is, the live endpoint is the unscoped build: one
app client, one role, and the whole portfolio for any authenticated caller.

**The application is the trust boundary for who the caller is.** `app.person_id` is an ordinary
setting, so anyone holding the `mcp_readonly` credential can set it to any person and read as them.
That is inherent to row-level security keyed on a session setting. What protects it is that the
credential sits in Secrets Manager, readable only by the Lambda's role. `principal_map` is readable
with no caller, because it has to be in order to resolve one, so the list of subjects and person
ids is not secret from that role either.

**Service principals share the token subjects' namespace.** `bizdata-checks` and `ceval-reviewer`
sit in `principal_map` beside token subjects, so a token whose `sub` were literally
`bizdata-checks` would resolve firm-wide. Cognito subs are UUIDs, so the risk is low. A real
deployment should still keep service principals out of the token path, for example by refusing
`kind = 'service'` when the caller came from a token, or by giving service names a prefix no
issuer can mint.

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
what the client claimed. They never carry the token, and never the `sub`, which is a stable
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
security on tables, but the two definer functions still fail closed on an empty `app.person_id`. So
`psql` as the owner with no caller sees no coverage weeks and no DSO, and nothing errors.
`scripts/sweep.sh` and `scripts/ceiling_report.sh` set `PGOPTIONS='-c app.person_id=-2'`, which is
the `bizdata-checks` service principal, and anyone running `db/checks/` by hand needs the same.

**Aurora is proved only against a fake.** There were no AWS credentials for this work:

- The Data API transaction sequence is tested against a fake `rds-data` client
  (`tests/test_dataapi_txn.py`).
- FORCE, `security_invoker` and the definer functions are documented to behave on Aurora
  PostgreSQL 16 as they do on community Postgres 16, but nobody has observed them there.
- On the aws backend, `seed.py` grants `scope_definer` to the master role and `CREATE` on `public`
  to `scope_definer`. Neither has run.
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

1. **A real principal mapping.** That means Cognito subjects in `principal_map` and an HR sync,
   with assignment dates, behind `engagement_access`. The scoping underneath is built and fails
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
