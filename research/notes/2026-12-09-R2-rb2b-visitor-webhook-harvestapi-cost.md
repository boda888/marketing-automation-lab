# R2 · RB2B visitor webhook + identity API, HarvestAPI cost per call (2026-12-09)

## Question
1. Website-visitor identification with RB2B: what does a visit event actually carry into n8n,
   what can its API do per call and at what cost, and what has to be added before a visit can
   trigger outreach? (R2 open question from 2026-11-03, when the support site was blocked.)
2. LinkedIn profile data per URL from HarvestAPI: how is cost reported and what multiplies it?

All vendor sites (rb2b.com, support.rb2b.com, intercom.help, harvest-api.com, apify.com,
docs.scalekit.com) failed DNS from this session, so the findings come from the vendors' own
npm packages, read in full. Nothing was run against a live API.

## Findings

### RB2B — two different products
- **Visitor webhook (the pixel product).** RB2B's own n8n community node `n8n-nodes-rb2b`
  1.0.3 (published 2025-11-14 by the RB2B maintainer account) documents the item a visit
  produces. Keys are title-cased with spaces; every value is a string:
  `LinkedIn URL`, `First Name`, `Last Name`, `Title`, `Company Name`, `Business Email`,
  `Website`, `Industry`, `Employee Count` (bucket, e.g. `"1-10"`), `Estimate Revenue`
  (e.g. `"$24M rev"`), `City`, `State`, `Zipcode`, `Seen At` (`"2025-11-14 11:39:15 +0000"`),
  `Referrer`, `Captured URL` (the page seen), `Tags` (one comma-joined string, e.g.
  `"Hot Page, Hot Lead"`). This is RB2B's **test payload**; real events may carry more
  (an `is_repeat_visit` flag was mentioned only in a 2026-11-03 search summary).
- **No event id, visitor id or session id** in that payload. A re-delivery or the same person
  on three pages in one visit cannot be told apart by id; dedupe has to be built from
  (`LinkedIn URL` or `Business Email`, `Captured URL`, `Seen At`).
- **The node itself:** fixed POST path `/webhook/rb2b/visitor` (one workflow per n8n instance
  can own it), no authentication option, `responseMode: onReceived` → RB2B gets `204` before
  the workflow runs, so a failed run is invisible to RB2B and needs the workflow's error
  workflow. Its `webhook()` reads the parameter `options.includeMeta`, which the node never
  declares in `properties`; in n8n reading an undeclared parameter without a fallback usually
  throws, so the node may fail on every delivery — **not run, inferred from the source**.
- **RB2B APIs (identity resolution, self-serve).** `@rb2b/rb2b-apis-mcp` 1.1.7 (2026-04-13,
  author "RB2B") targets `https://api.rb2b.com/api/v1` with an `Api-Key` header, sold in
  credits ("first 100 credits for just $9" — vendor README claim). This corrects the 2026-11-03
  search summary that the API was OEM-partner-only. Per-call costs from the package:

  | Endpoint (POST) | Input | Credits |
  |---|---|---|
  | `/credits` (GET) | — | 0 |
  | `/ip_to_company` | IP | 1 |
  | `/ip_to_hem` | IP | 1 (ranked MD5 / SHA256 hashed emails **with confidence scores**) |
  | `/ip_to_maid`, `/hem_to_maid` | IP / MD5 | 1 (mobile advertising ids) |
  | `/hem_to_linkedin`, `/hem_to_best_linkedin` | MD5 | 1 |
  | `/hem_to_business_profile` | MD5 | 2 |
  | `/linkedin_to_hashed_emails`, `/linkedin_to_best_personal_email`, `/linkedin_to_personal_email` | slug | 1 |
  | `/linkedin_to_mobile_phone` | slug | 3 |
  | `/linkedin_to_business_profile` | slug | 4 |

  Rate limit 50 requests / s **per endpoint** (429). `404` = "No record found"; the package does
  not say whether a 404 is charged. The MCP server calls the free `/credits` before every paid
  call and refuses when the balance is short. Its `email_to_*` tools post `{email}` to the
  `/hem_to_*` endpoints, which are documented for `md5` — either those endpoints accept both or
  the email tools fail (unverified).
- **What this means:** person-level visitor ID is an IP → hashed email → LinkedIn chain with a
  confidence score at each hop — a probabilistic match, not an identification. `ip_to_hem`
  returns several ranked candidates; the pixel product shows one person.
- **Plans (search summary, not opened):** RB2B's help centre says that from 2026-01-22 the
  Free plan resolves visitors only at **company level**; credits were replaced by
  "resolutions"; third-party pages list Starter $79 / Pro $149 / Pro+ $199 per month with
  per-resolution overage — figures differ between those pages.

### HarvestAPI — cost per call is in the response
- `@harvestapi/scraper` 1.5.38 (2026-12-03): base `https://api.harvest-api.com`, header
  `X-API-KEY`. **Every response carries `cost`, `payments[]`, `requestId`, `status`, `error`
  and `user.requestsConcurrency`**, so spend per row can be logged from the call itself
  instead of estimated from a price list.
- The SDK's `scrapeProfiles` / `scrapeJobs` / `scrapeCompanies` make one request per search
  page **plus one detail request per item by default**; `scrapeDetails: false` fetches only
  the pages (short items). `getProfile` takes `findEmail` and `skipSmtp`; `getProfileByEmail`
  is "a live search … a best-effort match: its accuracy is not guaranteed" (vendor's words).
- Price (search summary, not opened): HarvestAPI's Apify profile actor $4 per 1,000 profiles,
  $10 per 1,000 with email search.

## Apply
- **RB2B into n8n:** use the core Webhook node, not `n8n-nodes-rb2b` (no auth, fixed path,
  possible parameter error). RB2B's integration takes only a URL, so put a long random token in
  the path and reject anything else; set the workflow's Error Workflow, since RB2B already got
  its 204. First node after the trigger: a dedupe key `lower(LinkedIn URL or Business Email) +
  Captured URL + Seen At date`, then a per-person cooldown (e.g. 7 days) so one visit session
  does not create several tasks or sequence pushes.
- **Treat a visit as a signal on a known account, not a lead source.** Act only on pages that
  mean something (`Captured URL` matching pricing / demo / case-study paths, or `Tags`
  containing "Hot Page"), and keep `Captured URL` + `Seen At` as the evidence for any
  personalised line. Never write "I saw you visited…" to EU contacts; the person match is
  probabilistic (IP → hashed email with confidence).
- **RB2B API in Clay / n8n:** call `GET /credits` before a batch; cache `404`s by input so a
  re-run does not ask again; pace below 50 / s per endpoint. For phone, compare
  `linkedin_to_mobile_phone` (3 credits, a personal mobile) with your Trestle-checked
  waterfall — it still needs your consent / DNC gate.
- **HarvestAPI:** write the response's `cost` into a column per row and sum per run. In bulk
  scrapes, run pages with `scrapeDetails: false`, filter by ICP, then call `getProfile` only
  for rows that pass — the default fetches details for every search hit.

## Lab impact
- ROADMAP 03 "site visits" source: an RB2B webhook mapper — string fields trimmed, blanks to
  `None`, `Seen At` parsed with its offset (unparseable → reject), `Tags` split, evidence =
  `Captured URL` + `Seen At`, dedupe key built from person + page + time because there is no
  event id, identity marked `probabilistic`.
- 09 hygiene: vendor-published n8n trigger nodes can ship without auth — the planned
  `check_repo.py` webhook-auth rule should flag community trigger nodes too, not only the core
  Webhook node.

## Sources
- https://registry.npmjs.org/n8n-nodes-rb2b — opened 2026-12-09 (metadata; tarball 1.0.3 read: README.md, dist/RB2B.node.js)
- https://registry.npmjs.org/@rb2b/rb2b-apis-mcp — opened 2026-12-09 (tarball 1.1.7 read: README.md, dist/api.js, dist/config.js, dist/server.js)
- https://registry.npmjs.org/@harvestapi/scraper — opened 2026-12-09 (tarball 1.5.38 read: README.md, dist/types.d.ts, dist/index.cjs.js)
- https://registry.npmjs.org/-/v1/search?text=rb2b — opened 2026-12-09
- https://support.rb2b.com/en/articles/13285979-updates-to-rb2b-billing-and-subscription-plans-january-2026 — search summary, not opened (DNS-blocked)
- https://dupple.com/learn/rb2b-pricing — search summary, not opened
- https://apify.com/harvestapi/linkedin-profile-search/pricing — search summary, not opened
- https://docs.scalekit.com/reference/agent-connectors/harvestapi/ — search summary, not opened (DNS-blocked)
- Blocked 2026-12-09 (DNS): university.clay.com, knowledge.apollo.io, intercom.help, docs.scalekit.com, www.rb2b.com, api.apify.com, harvest-api.com
