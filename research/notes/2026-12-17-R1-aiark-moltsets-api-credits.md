# R1 · AI Ark and MoltSets over the API: credits per row, limits, statuses (2026-12-17)

## Question
1. Clay vs Apollo vs AI Ark vs MoltSets for company and people search: what each charges per
   returned row, how far a search can page, and what export / API limits apply. Open since
   2026-10-21. The course slides sold AI Ark + MoltSets as one $146 bundle with no API facts.
2. Apollo: is `organizations_bulk_enrich` charged per company? (Open since 2026-12-08.)

## Findings
Method: all vendor hosts were blocked this run (`docs.apollo.io`, `ai-ark.com`,
`docs.ai-ark.com`, `moltsets.com`, `developer.moltsets.com`, `api.moltsets.com`: proxy 403 /
ENOTFOUND). I opened npm packages instead. **MoltSets' own CLI** (`@moltsets/cli` 0.3.0,
2026-12-04, first-party: its commands are generated from the vendor OpenAPI spec). A
**third-party AI Ark plugin** (`@corsair-dev/aiark` 0.1.0, 2026-12-12) whose operation texts
quote AI Ark's docs (`docs.ai-ark.com/llms.txt`). A **third-party MoltSets adapter**
(`@absolutejs/engagement-moltsets` 0.0.3, 2026-12-16) whose README reports a live pilot on a
$27 account (2026-11-12). Nothing was called live by this run.

**AI Ark: credits by operation** (third-party, quoting the vendor docs)

| Operation | Credits | Limits / behaviour |
|---|---|---|
| People search `POST /v1/people` | 0.5 per returned person | ≤ 100 per page, ≤ 10,000 reachable; returns a `trackId` |
| People preview | 1 per page, whatever comes back | total count, no contact points |
| Company search (incl. lookalike) `POST /v1/companies` | 0.1 per company | ≤ 5 `lookalikeDomains` (domain or LinkedIn company URL) combinable with account filters; ≤ 100 / page, 10,000 reachable |
| Job-post search | 0.1 per result | hiring companies by job post + company filters |
| Find emails by `trackId` (async) | 1 per valid email found, 0 if none | `trackId` single-use, expires after 6 h; HTTPS callback + poll |
| Export people with email (async) | 0.5 per person + 0.5 per valid email | ≤ 10,000 people per job |
| Single enrich (AI Ark id / LinkedIn URL) | 1 if an email is found | Clay-envelope variant returns null data on a miss |
| Mobile phone finder | 5 per number found, miss free | |
| Reverse lookup (email / mobile) | 0.5 per request | charged per request, not per hit |
| Credit balance, job status, results, job list, lists | free | |

- Async jobs: results return **409** while an export is still running. Both verdicts, SMTP
  and `CATCH_ALL`, are "verified in real time by BounceBan". Undelivered jobs are refunded
  automatically within ≤ 10 h (`STUCK_SOFT_REFUND` / `STUCK_HARD_REFUND`). For those,
  status / results answer **403** and the results cannot be fetched, so the job must be
  resubmitted. Jobs refunded for having no result (`SEARCH_NO_RESULTS` / `NO_EMAILS_FOUND`)
  answer 200 with zeroed stats. A completion webhook is retried 3×. A re-send endpoint
  reports `delivered: false` inside an **HTTP 200**, so you have to check the body.
- Auth `X-TOKEN` header, base `api.ai-ark.com`. No inbound webhooks besides job completion.
- Pricing page (search summary, not opened): Starter ≤ 30K credits / month, Builder 60–300K,
  Scale 450K+; "$2–4 per 1,000 credits" above 30K; unused credits roll over on paid plans;
  API 50 / min, 200 / h, 600 / day on trial vs 300 / min, 18,000 / h on paid (column headers
  ambiguous); trial 100 credits.
- Cost per 1,000 rows (at the search-summary price of $2–4 per 1,000 credits): 1,000
  companies = 100 credits ≈ $0.20–0.40; 1,000 people with emails via export = 500 + up to
  500 credits ≈ $2–4. That is an estimate from two unconfirmed inputs, not a quote.

**MoltSets: plan records, not per-row credits** (first-party CLI)
- Search: `search_people` / `search_companies` return ≤ 25 per call (10 on Free).
  **Every returned record counts against the plan's search records**, and `total` is
  capped at 10,000 (paging continues past it). Excluded domains (`exclude_company_domain`,
  ≤ 100 values) **cost nothing**, so suppress inside the search. Parallel pages per plan:
  3 Free / Solo, 5 Pro, 8 Team / Max.
- Fair use: each response reports records left in a **5-hour and a weekly window**,
  separately for search and enrichment. 429 `fair_use_limit_exceeded` /
  `fair_use_requests_exceeded` carry `retry_after`. Separate token balances exist for
  regular tokens, phone, validation (1 per verdict, `unknown` free, ≤ 1,000 per call) and
  website scrape (1 per domain served; `pending` and `not_found` free).
- Batch: `linkedin_to_best_email`, `linkedin_to_business_email`, `linkedin_to_mobile_phone`
  take ≤ 100 LinkedIn URLs per call. Results are matched back by the echoed input, never by
  position. `not_found` is "a normal miss, not charged" (HTTP 200).
- Statuses the CLI writes per row: `ok`, `not_found`, **`restricted`** (the value exists but
  the plan withheld it: `personal_email_redacted` past the Team / Max personal-email cap of
  15,000 / 5 h and 75,000 / week, `personal_email_restricted`, `identity_hashes_restricted`).
  "Report these as plan limits, not as missing data." Also `skipped` (empty input),
  `dropped` (tokens ran out), `error` and `pending`.
- Email **risk grade A–F** = deliverability, not identity. A validated, B known engagement,
  C catch-all, D never send, F no signal. A missing grade means the scoring lookup was
  degraded and is read as F. "Keep C and F apart from A and B … they are unknown, not bad."
- Vendor's own agent rule: dry run (counts rows after dedupe, compares with the headroom),
  then 10 rows, then the full run. State is saved after every batch so a re-run resumes
  without re-sending inputs. Hosted MCP `https://mcp.moltsets.com/mcp` for one-off lookups;
  not in the MCP Registry (searched 2026-12-17).
- Third-party live pilot (2026-11-12, 50 company domains): work emails at 35 of 50 companies,
  42 after title-based recovery searches. One recovery was a **false employer match**:
  Calendly customers with booking-page sites came back under `calendly.com`. Name +
  company lookups were counted against the **search** quota, not enrichment. Account reads
  documented as free showed `1` token each in billing / usage. Search returns full contacts
  in the result itself, unlike Apollo's search-then-reveal.
- Plans: a competitor's comparison page (search summary, not opened, "as of 2026-11-11",
  public beta) lists $27 = 5,000 enrichment records / week and $97 = 75,000 / week; it says
  personal email is not included on the $397 / $997 tiers.

**Side by side (search + email for 1,000 people)**

| | Clay | Apollo | AI Ark | MoltSets |
|---|---|---|---|---|
| search charge | free (search summary) | 0 credits (search summary) | 0.5 / person, 0.1 / company | plan search records per row |
| email charge | per provider in the waterfall | 1 credit per match | 1 per valid email found | inside the record / plan |
| page size / reach | ≤ 100 per query (review) | `per_page` 100 | 100 / page, 10,000 | 25 / page, total capped at 10,000 |
| exclusions in search | — | — | — | yes, free (`exclude_*`) |
| async bulk | Clay tasks | sync ≤ 10 per bulk call | trackId jobs ≤ 10,000, callback | CLI batches ≤ 100, resumable |
| "plan withheld" state | — | — | — | `restricted` with a reason |

**Apollo `organizations_bulk_enrich`:** a search summary of Apollo's reference says
**1 credit per organisation**, ≤ 10 domains per call, the same rate as single org enrich, and
(third-party mirror) a rate limit of 50% of single org enrichment. Not opened, so the
question stays open. In practice, assume it is charged.

## Apply
- MoltSets: always pass customers, open deals and already-pulled domains in
  `exclude_company_domain` (≤ 100 per call). Excluded rows cost nothing, while filtering
  afterwards burns search records. Probe with `limit 1` and read `total` before paging.
- MoltSets in Clay / n8n: map `restricted` to its own column value ("plan withheld"), not
  to "not found". Otherwise rows get sent down the waterfall to pay a second provider for a
  value MoltSets has. Send only A / B grades. Route C (catch-all) and F (no signal) to your
  verifier, and suppress D.
- Check the employer on every MoltSets / AI Ark domain match before sending. The pilot's
  booking-page case (SaaS customers filed under the SaaS vendor's domain) is a classic
  wrong-company email.
- AI Ark: use company search (0.1) for lookalikes and the account list, then people search
  (0.5 per person) only on companies that passed your ICP gate. Each people search's
  `trackId` buys emails once within 6 h, so start the email job straight away. Check
  `exports.list` daily for `fullyRefunded` jobs and resubmit them. The money comes back,
  the leads don't.
- Apollo org enrichment: budget 1 credit per company until `usage_stats` before / after a
  10-row call proves otherwise.

## Lab impact
04 (enrichment): two states the status ladder does not yet name. A provider answer "value
exists, plan withheld" (`restricted` + reason) must not count as `not_found` nor trigger the
next waterfall provider. An async job that was refunded for non-delivery must be
resubmitted, not read as a miss. Root `ROADMAP.md` 04 item edited. MoltSets risk grades map
onto the existing checks: C → catch-all, F / missing → unknown, D → invalid.

## Sources
- https://registry.npmjs.org/@moltsets%2Fcli (tarball 0.3.0: `README.md`, `skills/moltsets-cli/SKILL.md`, `dist/cli.js`) — opened 2026-12-17 (first-party)
- https://registry.npmjs.org/@corsair-dev%2Faiark (tarball 0.1.0: `README.md`, `dist/index.js`) — opened 2026-12-17 (third-party)
- https://registry.npmjs.org/@absolutejs%2Fengagement-moltsets (tarball 0.0.3: `README.md`) — opened 2026-12-17 (third-party, reports a live pilot)
- https://registry.npmjs.org/-/v1/search?text=moltsets and ?text=aiark — opened 2026-12-17
- https://registry.modelcontextprotocol.io/v0/servers?search=moltsets (also `aiark`, `ai-ark`: no results) — opened 2026-12-17
- https://ai-ark.com/pricing/ — search summary, not opened (ENOTFOUND)
- https://leadmagic.io/alternatives/moltsets-alternative — search summary, not opened (competitor page)
- https://docs.apollo.io/reference/bulk-organization-enrichment — search summary, not opened (ENOTFOUND)
