# 04 · Waterfall enrichment + email verification + CRM dedupe

**The pain:** enrichment quietly burns credits and still misses. A waterfall
step had an empty input mapping, so a provider was called with nothing and
coverage sat near 45% until someone noticed. A provider was sent the string
`"Unknown"` as a LinkedIn URL and charged for it. Synthetic test rows reached a
paid provider. Afterwards, nobody could say which provider supplied which
email. The fix is a waterfall in code: an explicit run condition, cheap
providers first, stop at the first acceptable answer, placeholders that never
leave the building, and a record of every attempt.

v0.1.0: the provider interface, the waterfall runner, offline fakes, an
input-mapping preflight, a coverage report, per-record credit budgets with a
result cache and timeouts kept as "outcome unknown", the email status ladder
with ZeroBounce, NeverBounce and MillionVerifier result mappings, an email precheck without
SMTP probing that feeds the ladder, contact dedupe into one identity-consistent
person record with provenance, provider adapters for Apollo People Match (single and
bulk) and a Clay table (push a row, take the HTTP API column's callback), a batch
pipeline that runs all of it in one pass behind a FastAPI endpoint, and an offline demo
(synthetic `.example` dataset + fake providers) with an n8n workflow that routes each person
on its action. Matching against existing CRM records is next (see
[ROADMAP](../../ROADMAP.md#04--waterfall-enrichment--email-verification--crm-dedupe)).

## Architecture

```
LeadRecord(record_id, fields)          placeholders ("Unknown", "N/A", "-", "") → None
   │
   ▼
Waterfall(field, providers, run_if, accept)
   ├─ run_if false (default: field already filled) ──► NOT_RUN, no calls
   └─ for each provider, in order:
        paid provider + fixture record        ──► skipped_fixture
        no complete input set                 ──► skipped_missing_inputs
        call with only that set's fields      ──► found → stop, answered_by
                                                  not_found / rejected / error → next
   ▼
WaterfallOutcome: status, value, answered_by, attempts[provider, status, inputs_used, cost]
   │
   ▼
coverage(outcomes) ──► found / run records, found / input records, per-provider hits / calls, cost

check_mappings(waterfall, records)   dry run before any paid call: who can be fed, what is missing
```

## What exists now

| piece | rule |
|---|---|
| `LeadRecord` | stable `record_id` (not a placeholder) + named fields; placeholders become `None` |
| `is_fixture` | any field on a reserved test domain (`.example`, `.test`, `.invalid`, `.localhost`, `example.com/net/org`, RFC 2606 / 6761) |
| `Provider` protocol | `name`, `output_field`, `input_sets` (alternative required-field sets, preferred first), `paid`, `max_cost` (most one call can bill), `lookup(inputs) → ProviderResult` |
| `Waterfall` | one field, ordered providers; misconfiguration (no providers, duplicate names, wrong output field, empty input set) fails at construction |
| run condition | explicit `run_if`; default: run only while the field is empty |
| acceptance | optional `accept(value)`; a rejected answer (e.g. a role address) moves on to the next provider |
| fixtures | a `paid=True` provider never receives a fixture record |
| attempts | every provider gets one entry: status, the input *field names* used (never values), credits charged, the provider's own status as context |
| outcome | `found` / `not_found` (something was called) / `not_run` / `no_eligible_provider` (every provider skipped) / `budget_spent` (nothing found, a provider skipped for budget) / `outcome_unknown` (nothing found, a call timed out) / `withheld` (a provider has the value but its plan held it back) |
| budget | `run(record, budget=CreditBudget(5))`: one budget per record, shared by its email / phone / ... waterfalls; a provider whose `max_cost` no longer fits is `skipped_budget` and a cheaper one after it may still run; `run_many(..., budget_per_record=5)` |
| cache | `ResultCache`: a value or a clean miss is stored per provider + output field + exact inputs; the same lookup again (duplicate rows, re-runs) is replayed at 0 credits, marked `cached`, and still goes through this waterfall's `accept`; errors and timeouts are never cached |
| timeouts | `ProviderTimeout` → `outcome_unknown`: the call may have been processed and billed, so the budget is booked at `max_cost` and nothing is cached — inspect before replaying, never treat it as a free miss |
| withheld | `ProviderResult(withheld=reason)` (e.g. MoltSets `personal_email_redacted`, reset after 5 h): not a miss. By default the run stops there instead of paying the next provider for a value that exists; `on_withheld="continue"` tries the rest. Never cached; the pipeline sends the person to `review` with `waterfall_value_withheld`, not `no_email` |
| `run_many` | refuses duplicate `record_id`s: ids are the keys later steps update by |

**Before a run — `check_mappings(waterfall, records)`** calls nothing. Per
provider it reports how many records the waterfall would run on have a complete
input set, how many a paid provider must skip as fixtures, and which required
fields are missing. Findings:

| code | severity | when |
|---|---|---|
| `INPUT_FIELD_EMPTY_EVERYWHERE` | error (warning if another input set of the provider still works) | a required field is empty or a placeholder in every record: unmapped column or typo |
| `NO_ELIGIBLE_RECORDS` | error | the provider would never be called |
| `LOW_ELIGIBILITY` | warning | fewer than `min_eligible` (default 50%) of run records can be fed |
| `RECORDS_WITHOUT_PROVIDER` | warning | some run records fit no provider at all |

`report.ok` is false on any error, so an n8n step can stop before spending credits.

**After a run — `coverage(outcomes)`**: every ratio is a `Ratio` carrying its
denominator name (`records the waterfall runs on`, `input records`, `calls to
this provider`), and `0/0` is `None`, not 0%. Per provider: calls (skips
excluded), accepted answers, rejections, errors, credits; overall credits and
credits per record found. Cache replays (`cached`) and timed-out calls (`unknown`)
are counted apart from calls.

**Email status ladder — `assess_email` / `assess_outcome`.** A found address
is not a valid address, and the rows left after removing the invalid ones are
not "verified". Each address earns its rung from explicit checks of *that*
address:

| status | when | reason codes |
|---|---|---|
| `found` | an address + the provider that found it, no usable check | `no_check`, `only_stale_checks` |
| `checked` | a named checker looked at it on a known date, verdict not a clean independent "valid" | `catch_all`, `unknown`, `checked_by_finder_only` |
| `verified` | deciding check says valid, within `max_age` (default 90 days), checker ≠ finder | `valid` |
| `invalid` | deciding check says invalid or do-not-mail (spam trap, abuse, ...) | `invalid`, `do_not_mail` |

- `EmailCheck` = address, checker, timezone-aware `checked_at`, normalised
  `result`, the checker's own code as `provider_status` (context). A check
  dated after `now` raises; a placeholder checker name is rejected.
- Checks of another address (e.g. the old employer's email) are ignored and
  counted in `checks_ignored`.
- Deciding check: the newest fresh conclusive one; `unknown` decides only
  when nothing else is fresh; same timestamp → the most cautious result.
- The finder's own label never verifies its own answer unless
  `require_independent=False` is passed on purpose.
- `EmailCheck.from_zerobounce(email, status, sub_status, checked_at=...)` maps
  ZeroBounce's `status` values (`valid`, `invalid`, `catch-all`, `unknown`,
  `spamtrap`, `abuse`, `do_not_mail`, from `ZBValidateStatus` in
  zerobouncesdk 2.2.4); an unmapped status raises instead of guessing. `valid`
  with a held sub-status reads as `unknown`, so it cannot verify:
  `ai_agent_mailbox` (comes with `valid` or `catch-all`, meaning undocumented)
  and `allowed` (the account's own allow filter, not a mailbox check — vendor
  MCP 0.8.0 README, R3 2026-12-19).
- `read_zerobounce(body, checked_at=..., email=...)` reads a whole `/validate`
  or `/validatebatch` body and splits it into `checks`, `pending` and `failed`:
  a greylist re-check body with only `Message` is pending (not `unknown`);
  batch `errors[]` entries are failed, never checks (the vendor's n8n node 1.1.7
  emits them as items without `status`); an error for `all` addresses or a
  top-level `error` raises `ZeroBounceCallError`; a result without `address` /
  `status`, or for another address than `email`, raises. `processed_at` is not
  used as the check time — the caller passes `checked_at`.
- `EmailCheck.from_neverbounce(email, result, flags, checked_at=...)` maps
  NeverBounce's single-check `result` by name or code (`valid` 0, `invalid` 1,
  `disposable` 2 → do-not-mail, `catchall` 3, `unknown` 4, from NeverBounce's
  own n8n node 1.0.20); flags are kept as context. Map `result`, never the
  node's `email_verified`: that flag is true for every address it checked.
- `EmailCheck.from_millionverifier(body, checked_at=..., email=...)` maps a
  MillionVerifier `GET /api/v3` body by `resultcode` (1 `ok`, 2 `catch_all`,
  3 `unknown`, 5 `disposable` → do-not-mail, 6 `invalid`; spec fetched
  2026-12-08 as embedded in `@corsair-dev/millionverifier` 0.1.0, R3
  2026-12-19). MillionVerifier answers failures with HTTP 200, so code 4 /
  `result: "error"` / a non-empty `error` raise (not checked — retry, never
  `invalid`), `livemode` other than `true` raises (demo-key results look
  real), and `resultcode` and `result` must agree; `subresult` is context.
- `read_email_lookup(body, email_key=..., cost=...)` reads a MoltSets lookup
  envelope (`@moltsets/cli` 0.3.0, R1 2026-12-17): `not_found` with a plan
  boundary is `withheld`, a plain `not_found` is a free miss, the A–F risk grade
  stays context (missing = F) and a D-graded address is no answer.
  `read_validation(body, asked, checked_at=...)` turns `validate_emails` verdicts
  into checks matched by the echoed address (`unknown` → unknown, `valid` with a
  D grade → do-not-mail, item errors → `failed`, absent → `missing`, an address
  nobody asked about raises).
- `ladder_summary(assessments)` counts each rung as a `Ratio` over
  `emails found` (an address assessed twice raises); `sendable` = verified.

**Email precheck — `EmailPrecheck(resolver).check(email)`**, no SMTP. It can
rule an address out, never in: its best result is `unknown`, so on its own it
lifts an address to `checked`, never `verified`. `report.to_check(checked_at=...)`
turns it into an `EmailCheck` by checker `lab-precheck`.

| finding | severity | result | rule |
|---|---|---|---|
| `syntax_invalid` | block | invalid | dot-atom local part ≤ 64, LDH labels ≤ 63, a dot, non-numeric TLD, address ≤ 254; quoted or non-ASCII local parts refused; no DNS query spent |
| `domain_not_found` | block | invalid | NXDOMAIN |
| `null_mx` | block | invalid | MX `0 .` (RFC 7505: accepts no mail), also when mixed with other MX records |
| `no_mail_host` | block | invalid | no MX and no A/AAAA |
| `disposable` | block | do not mail | domain or a parent domain on the blocklist; checked before DNS |
| `implicit_mx` | risk 20 | unknown | no MX but an A/AAAA host (RFC 5321 fallback) |
| `dns_temp_error` | risk 30 | unknown | timeout / SERVFAIL / unparseable MX: never read as "no mail host" |
| `role_address` | risk 30 | unknown | `info@`, `sales@`, `support+eu@`, ... |
| `catch_all_domain` | risk 40 | catch-all | the caller passes domains it knows are catch-all; `catch_all_domains(checks)` collects them from an independent verifier's earlier checks (never from the precheck itself) |
| `non_ascii` | risk 20 | unknown | IDN domain, looked up as its A-label |

Any block → risk 100; otherwise risks add up, capped at 100. DNS answers are cached per
domain in one `EmailPrecheck`, so 500 contacts at one company cost one MX query. The
resolver is injectable (`FakeResolver` for tests); the disposable and role lists are
small built-in samples, replaceable: `load_domain_list(path)` reads the one-domain-per-line
format of the CC0 [disposable-email-domains](https://github.com/disposable-email-domains/disposable-email-domains)
blocklist (~9,900 domains on 2026-10-25), and the role sample is a subset of the MIT
`role-based-email-addresses` 3.1.0 package.

**Contact dedupe — `dedupe_contacts(candidates, source_priority=...)`.** Candidates for
one person arrive from several sources; downstream steps must all read the *same* merged
record, or one of them builds an email on the old employer's domain.

| rule | detail |
|---|---|
| strong keys | LinkedIn profile (`linkedin.com/in/<slug>` from any `*.linkedin.com` host, query / trailing path dropped; company pages are not keys) → email (case-insensitive); either joins, and joins chain |
| weak key | normalised name (case, accents, punctuation) + company domain (`www.` and URL dropped); joins only when the rows sharing it carry at most one LinkedIn profile |
| same name, two profiles | two people; a profile-less row with that name joins neither: `ambiguous_name_match` |
| field values | newest `observed_at` wins; same date → `source_priority`, then input order; each field's `provenance` = source, candidate id, date |
| conflicts | a field seen with values that differ after normalisation lists them all (old employer kept, not lost) |
| identity check | email domain ≠ chosen company domain (subdomains allowed): `email_domain_mismatch`; two profiles joined by one email: `conflicting_linkedin_profiles`; any finding → `review` |

Placeholders never match (`"Unknown"` is not a key), duplicate `candidate_id`s raise,
`person_id` is the group's first candidate in input order, and matching is union-find over
key indexes, so 2,000 rows of one company stay fast.

**Apollo adapter — `ApolloPeopleMatch(transport)`**, a `Provider` for `email` over
`POST https://api.apollo.io/api/v1/people/match` (header `x-api-key`, JSON body).

| rule | detail |
|---|---|
| inputs | `linkedin_url`, else `first_name` + `last_name` + `company_domain` (sent as `domain`, `www.` / URL stripped); any other field or a placeholder raises |
| reveals | `reveal_personal_emails` and `reveal_phone_number` always `false`: work email only; a phone reveal needs a `webhook_url` and answers asynchronously |
| old employer | Apollo matches `domain` against a current *or previous* employer; a person whose `organization.primary_domain` differs from the domain sent is no answer (`apollo:employer_mismatch:<domain>`) |
| label | Apollo's `email_status` is kept as `provider_status` (`apollo:verified`, ...): context only, the ladder never lets the finder verify its own email |
| no email | `person: null`, no email, a placeholder or a locked `email_not_unlocked@...` value → no value, 0 credits (`charge_on_miss=True` if your plan bills misses) |
| errors | 401 / 403 → `ApolloAuthError`, which stops the run instead of skipping Apollo on every record; 429 / 5xx / network → `ProviderError` (next provider); timeout → `ProviderTimeout` (`outcome_unknown`, booked at `max_cost`) |
| test data | `UrllibTransport` (stdlib, live) refuses a body on a reserved test domain before any request; `FakeApolloTransport` answers offline by LinkedIn URL or domain and records every request |

**Apollo bulk — `ApolloBulkMatch(ApolloPeopleMatch(transport))`**, the same provider fed
by `POST /api/v1/people/bulk_match` (10 people per call). `bulk.prefetch(records)` sends the
records the waterfall would send to Apollo; `Waterfall("email", [..., bulk])` then serves
each record its own answer, with the same rules as People Match (old employer, labels,
credits).

| rule | detail |
|---|---|
| what is sent | records whose field is still empty (or `run_if`), not fixtures, with a complete input set; identical inputs once; chunks of `batch_size` ≤ 10 |
| alignment | `matches` must have one entry per detail, and every returned `linkedin_url` must equal the one sent in that slot; otherwise the whole chunk is `outcome_unknown` (it may have been billed), never a guess, so one person's email never lands on another row |
| faults | timeout → the chunk's records `outcome_unknown` (budget booked at `max_cost` when the waterfall reaches them); 429 / 5xx → `error`, the waterfall moves on; 401 / 403 → `ApolloAuthError` stops the prefetch |
| billing | an answer is served once with its credits; a duplicate record gets the value at 0 credits; a second `prefetch` never re-sends answered inputs |
| not prefetched | one People Match call (`fallback=False` → `ProviderError`, no per-record calls) |
| report | `BulkReport`: chunks (size, status), `sent` / `skipped` per record id with the reason, duplicates, credits |

Prefetch only records that will reach Apollo (run the cheaper providers first, bulk the
leftovers); otherwise credits go to records an earlier provider would have answered.

**Clay adapter — `ClayEmail(transport, clock)`**, a `Provider` for `email` backed by a Clay
table. Clay answers by callback, not in the response, so the waterfall runs twice:

```
run 1: lookup ─► POST row {linkedin_url, company_domain, lab_ref} to the table webhook
                 ─► ClayPending (outcome_unknown → pipeline: review), credits booked once
Clay:  table enrichments ─► HTTP API column POSTs {lab_ref, work_email, company_domain, ...}
lab:   check_callback_secret(headers) ─► clay.receive(body) ─► accepted / duplicate / unknown_ref / malformed
run 2: lookup ─► the stored answer (found, answered_by = clay, 0 credits)
```

| rule | detail |
|---|---|
| input sets | `linkedin_url + company_domain` → `first_name + last_name + company_domain` → `linkedin_url`; only the matched set is sent, placeholders refused |
| correlation | `lab_ref` = hash of exactly the inputs sent; a callback for a ref the lab did not push (or no longer waits on) is `unknown_ref` and writes nothing |
| once only | the same inputs are pushed once; waiting (`pending`), a push that timed out (`push_timeout`, counted: the row may have landed) and no callback after `callback_timeout` (`no_callback`) are all `ClayPending`, never a re-push and never a free miss; `forget(ref)` re-pushes on purpose |
| answer checks | company domain in the callback ≠ the one sent → `clay:employer_mismatch:<domain>`, no value; an email cell holding error text, `"null"` or an object → `clay:no_email`; first callback wins, a forced re-run of the column is `duplicate` |
| quota | a webhook takes 50,000 submissions in its lifetime (deleting rows does not give them back): `ClayQuotaError` before the POST that would pass it; set `submitted` to the count Clay shows |
| faults | 401 / 403 / 404 (bad token, deleted webhook) → `ClayAuthError` stops the run; 429 / 5xx → `ProviderError`, not counted, the waterfall moves on |
| auth | the live `UrllibTransport` sends the webhook token as `x-clay-webhook-auth` and refuses reserved test domains before any request; HTTP API column callbacks are unsigned, so put a shared secret header in the column and check it with `check_callback_secret` (constant time); Clay's signed webhooks are checked with `verify_clay_signature` (`X-Clay-Signature: sha256=<hex HMAC-SHA256 of the raw body>`) |

The provider's pending / results maps live in memory; keep the `ClayEmail` object (or persist
both maps) between the push run and the callback run.

**Batch pipeline — `EnrichmentPipeline(waterfall, resolver).run(candidates, checks, now=...)`.**
Every step reads the same merged person record, so a fix in one step cannot be undone by a
stale copy in the next:

```
candidates ─► dedupe_contacts ─► email waterfall ─► precheck ─► ladder ─► action per person
```

| step | rule |
|---|---|
| dedupe | `dedupe_contacts(candidates, source_priority=...)`: one `PersonRecord` per person |
| waterfall | the `email` waterfall (a phone one is refused) on each person; runs only where the email is still empty, one `CreditBudget(budget_per_record)` per person, one `ResultCache` per batch (pass `cache=` to share answers across batches on purpose) |
| email used | the waterfall's answer if it found one (`email_source` = provider), else the merged record's email (`email_source` = its source) |
| identity | `email_domain_mismatch` is judged on the address actually used, *after* the waterfall (dedupe's own flag is recomputed, not copied); an address that two people ended up with → `email_shared_with_other_person` on both; a timed-out paid call → `waterfall_outcome_unknown` |
| precheck | one `EmailPrecheck` per batch (one DNS query per domain); catch-all domains = `known_catch_all` + `catch_all_domains(checks)`, so a verifier's catch-all verdict on one colleague holds the whole domain back from `send` |
| ladder | `assess_email` with that address's own earlier checks plus the precheck (`lab-precheck`, dated `now`) |

| action | when (first rule that matches) |
|---|---|
| `suppress` | the ladder says invalid / do-not-mail (beats findings: never mail it) |
| `review` | any finding (dedupe's or the pipeline's) |
| `no_email` | no address from the record or the waterfall |
| `send` | `verified`: a fresh, independent valid check |
| `verify` | anything else (`found` / `checked`): run an independent verifier first |

`BatchResult` carries every `PersonResult` (person, email + source, waterfall outcome,
precheck, assessment, findings, action), counts per action, the ladder summary over
*distinct* addresses (a shared address counts once) and the waterfall's coverage and credits.

**API — `create_app(pipeline)`** (FastAPI). The caller wires providers and the resolver; the
service never picks a paid provider or a live resolver itself.

| route | detail |
|---|---|
| `GET /healthz` | status, version, the email providers wired, in order |
| `POST /v1/enrich/batch` | `{candidates, checks?, now?}` → `BatchResult`; more than 500 candidates → 413; duplicate `candidate_id`, a check dated after `now`, a date without a timezone → 422 |

`FakeProvider` answers from a lookup table, can simulate faults (`ProviderError`),
timeouts (`ProviderTimeout`) and billing only on hits (`charge_on_miss=False`), and records every call so
tests can assert what was — and was not — sent.

## Run it

```bash
python -m pip install -e ".[dev]"
python -m pytest -q
```

```python
from enrichment import FakeProvider, LeadRecord, Waterfall

li = (("linkedin_url",),)
cheap = FakeProvider("cheap", "email", li, answers={}, cost_per_call=0.5)
pricey = FakeProvider(
    "pricey", "email", li, answers={"https://www.linkedin.com/in/ada": "ada@northwind.example"}
)
out = Waterfall("email", [cheap, pricey]).run(
    LeadRecord(record_id="lead-1", fields={"linkedin_url": "https://www.linkedin.com/in/ada"})
)
out.status, out.answered_by, out.cost  # found, 'pricey', 1.5
```

Serve the pipeline (an app module of your own wires real or fake providers):

```python
# my_app.py
from enrichment import EnrichmentPipeline, FakeResolver, Waterfall
from enrichment.api import create_app

app = create_app(EnrichmentPipeline(Waterfall("email", [cheap, pricey]), FakeResolver({})))
```

```bash
uvicorn my_app:app --port 8004
```

**Offline demo.** `enrichment.demo:app` wires one free `FakeProvider` and a `FakeResolver`
that answer [`examples/demo-batch.json`](examples/demo-batch.json): 8 candidates from three
sources (fictional `.example` companies) and one ZeroBounce check. They become 7 people and
every action at least once: a verified address (`send`), an address with no check and a
found one with no check (`verify`), an old employer's address and a timed-out finder call
(`review`), a null-MX domain (`suppress`), a person with nothing to look up (`no_email`).

```bash
uvicorn enrichment.demo:app --port 8004
curl -s localhost:8004/v1/enrich/batch -H 'content-type: application/json' \
  -d @examples/demo-batch.json | python -m json.tool
```

**n8n — [`n8n/enrich-and-route.json`](n8n/enrich-and-route.json).** Webhook
(`POST enrichment/batch`, body `{candidates, checks, now}`) → Config (`enrichment_url`,
default `http://enrichment:8004`) → HTTP Request `POST /v1/enrich/batch` → the webhook gets
the summary (`candidates_in`, `people`, `actions`, `cost`) while Split Out sends one item per
person into a Switch on `action`:

| output | goes to |
|---|---|
| `send` | sequencer queue — the only path that reaches it |
| `verify` | an independent verifier, then post the batch again with the new check |
| `review` | human review |
| `suppress` | suppression list |
| `no_email` | hold until another source has an address |
| anything else (fallback output) | human review, never the sequencer |

The HTTP node has **no retry**: the endpoint can call paid finders, and a retried batch after
a timeout buys the same lookups again (the result cache lives per batch). Its timeout is
120 s and its error output answers the webhook with 502 and routes nobody; re-post a failed
batch on purpose. The queue nodes are No-Ops to replace with your sequencer / CRM / sheet
nodes. Tests check the workflow against the API (path, body fields, response fields read,
one Switch output per `NextAction` plus a wired fallback) and push every demo person
through the Switch to the queue for its action.

## Limits

- The Apollo request shape comes from open-source integrations of the endpoint
  (Activepieces `@activepieces/piece-apollo` 0.2.1, Pipedream `@pipedream/apollo_io`
  0.7.1) and Apollo's own MCP plugin skills; docs.apollo.io was unreachable from the run
  environment (2026-10-21, 2026-10-26). The response fields read (`person.email`,
  `email_status`, `organization.primary_domain`), the locked-email placeholder and
  "credits only when data comes back" are from knowledge and search summaries, not a
  page opened; `UrllibTransport` has never called Apollo. Bulk match: the 10-per-call
  limit is from Apollo's MCP plugin skill (`sequence-load`); the `details` / `matches` shape
  and "one entry per detail, in order, `null` for a miss" come from a search summary and a
  third-party client (laravel-apollo), so `ApolloBulkMatch` refuses any answer it cannot
  align.
- The Clay adapter's shapes come from search summaries, not pages opened: Clay University /
  developers.clay.com, community.clay.com and every other Clay host were unreachable from the
  run environment (2026-10-31: DNS not allowed / proxy 403). Taken from those summaries: the
  50,000 lifetime submissions per webhook source, the `x-clay-webhook-auth` header (one
  community answer), the HTTP API column posting a configured JSON body, and
  `X-Clay-Signature` = `sha256=` + HMAC-SHA256 hex of the raw body for routine-run webhooks.
  The callback body is the lab's own contract (you configure the column), and
  `UrllibTransport` has never called Clay. The 404-means-deleted-webhook mapping is an
  assumption.
- `ResultCache` is in memory with no expiry: a long-lived store needs a freshness
  window (a contact's email changes when they change jobs) — not built yet.
- The ladder consumes checks; it does not run them. No verifier adapter
  calls an API yet; only ZeroBounce's and NeverBounce's result names are
  mapped (taken from their published SDK / n8n node packages; the vendors'
  docs pages were unreachable on 2026-10-22 and 2026-10-24).
- The precheck has no live DNS adapter yet (only `FakeResolver`), and no catch-all
  detection of its own: that needs an SMTP probe, deliberately not built. RFC 7505 /
  5321 rules come from knowledge plus a search summary; rfc-editor.org and
  datatracker.ietf.org were unreachable on 2026-10-25.
- Cost is reported as provider credits, not money.
- Fixture detection looks at domain-like field values only; a fixture with no
  domain, email or URL field is not recognised.
- The pipeline and the API are tested offline only (`FakeProvider`, `FakeResolver`,
  FastAPI `TestClient`). The n8n workflow is structure-tested against the API and n8n's
  node source on GitHub (HTTP Request V3 options, `onError` values, Switch 3.x); it has
  never been imported into a live n8n instance (docs.n8n.io unreachable 2026-10-30).
- Nothing here has run against a live provider.
