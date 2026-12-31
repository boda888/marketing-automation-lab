# R3 · MillionVerifier rate limit, "risky" credits and unknown drift; PAYG price per check (2026-12-31)

## Question
The R3 point open since 2026-12-19: MillionVerifier's numeric rate limit, its `subresult` /
`quality` value lists, and whether `catch_all` / `unknown` really leave `credits` unchanged.
Side question: a dated price per check for MillionVerifier vs ZeroBounce (ZeroBounce's STACK
price was `?`).

## Findings
Method: vendor hosts were refused again by the session's network policy
(developer.millionverifier.com, help.millionverifier.com, www.zerobounce.net,
api-docs.icypeas.com, docs.bounceban.com, neverbounce.com, jentic.com, martechedge.com).
The main source opened is a practitioner's public multi-provider verification tool,
`centminmod/validate-emails` (README, raw from GitHub). Its author runs MillionVerifier,
ZeroBounce and seven other verifiers through their APIs, links the vendor help pages
behind each limit and quotes MillionVerifier support emails. It is one practitioner's
account, partly from 2023–2024 with a price refresh dated 2026-06-24: first-hand, but not
first-party docs. Packages `@activepieces/piece-millionverifier` 0.2.2 (2026-11-27) and
`@pipeworx/mcp-millionverifier` 0.2.2 (2026-11-17) were read, not run. Nothing was called
against a live API.

**Rate limits (practitioner's table, citing MillionVerifier / ZeroBounce help pages):**
- MillionVerifier single-check API: **400 emails/s per unique IP address**, with per-check
  latency "as low as 100 ms" (measured: 0.46 s average, 0.55 s max on the author's runs).
  No per-minute limit is documented.
- MillionVerifier bulk files: **at most 2 files verified at a time** when each file has
  more than 1,000 emails; up to **1 million emails or 100 MB per file**.
- ZeroBounce: "50,000 per 10 s but 1 min block" (the author's reading of ZeroBounce's API
  rate-limits page). Going over it blocks the key for a minute; it does not slow it down.

**Credits on "risky" results: support's own wording, quoted by the practitioner.**
"we don't deduct credits for emails marked as 'Risky' during API calls. You won't see a
credit refund for these in your Credit Balance because we only charge for emails identified
as 'Good' or 'Bad.' The credits for 'Risky' emails aren't taken away in the first place."
For bulk uploads the author saw the opposite bookkeeping: the credit is taken, then a
**refund** line for each `catch_all` / `unknown` row appears in the billing log. So on the
single API, `credits` does not move on a risky result. On bulk, the balance drops first and
comes back later, so reading it mid-file overstates the spend. Quality buckets used by the
vendor and third parties: Good = `ok`; Bad = `invalid`, `disposable`; Risky = `catch_all`,
`unknown` (help-page wording is a search summary, not opened; consistent with the support
quote).

**`unknown` is not stable for the same address.** The author's `user@yahoo.com` (a real,
valid mailbox) came back `ok` on the single API and `unknown` in every bulk run of the same
15-address list. MillionVerifier support said the result depends on "which server was used
for the verification" and that "if you try to verify some emails multiple times, they might
eventually return an 'Unknown' result". The author's conclusion: never suppress on
MillionVerifier `unknown`; act only on `invalid` / `disposable`, and send unknowns to a
second verifier.

**`subresult`:** no value list in any source reachable today. One observed value:
`result: "invalid"` with `subresult: "dns_error"` (domain with no working DNS). The
Activepieces piece shows `quality` as a plain string column; neither package enumerates it.
This part of the question stays open.

**PAYG price per check, "taken directly from each provider's live page" on 2026-06-24 by
the practitioner (USD, one-time non-expiring credits):**

| Bundle | MillionVerifier | ZeroBounce |
| --- | --- | --- |
| 2k | $4.90 ($0.00245) | $39 ($0.0195) |
| 10k | $39 ($0.0039) | $129 ($0.0129) |
| 100k | $149 ($0.00149) | $649 ($0.00649) |
| 1m | $449 ($0.000449) | — |

MillionVerifier's ladder runs up to 50m ($8,499). Subscriptions are "often cheaper per
credit at the same volume". MillionVerifier's 10k bundle costs more per check than its 2k
one, so check the live page before buying. At 100k, ZeroBounce costs about 4× as much per
check, and more than that once risky results are free at MillionVerifier.

## Apply
- **n8n / Clay: run MillionVerifier first, ZeroBounce only on its risky rows.** Risky
  (`catch_all`, `unknown`) costs nothing on the single API, so a 100k bundle ($149, 2026-06-24) covers
  more than 100k first-pass checks. Then send only `resultcode` 2 / 3 to ZeroBounce
  (activity data, Phase 2). That is where the 4× price buys something.
- **Never suppress or delete on MillionVerifier `unknown` (resultcode 3).** The same live
  mailbox can flip between `ok` and `unknown` from run to run. Schedule a re-check, or a
  second verifier, and suppress only on `invalid` / `disposable` (5 / 6).
- **n8n concurrency:** 400/s per IP is far above what an n8n Loop or a Clay column sends,
  so throttling for MillionVerifier only matters in parallel scripts. For ZeroBounce, stay
  well under 50,000 per 10 s per key: going over blocks the key for a full minute. Retry on
  Fail with a 60 s+ wait, not 1 s.
- **Bulk cost per list:** do not read `credits` while a bulk file is running. The risky rows
  are refunded later, so compute spend from `fileinfo` (`ok` + `invalid` + `disposable`) once
  the file is `finished`. Split big lists into ≤ 1m-email files, and queue no more than 2 at a
  time.

## Lab impact
None to code. The 04 ladder already lets the newest *conclusive* fresh check decide, and lets
`unknown` decide only when nothing conclusive exists (`_deciding` in
`projects/04-enrichment-verification/src/enrichment/ladder.py`). So a later MillionVerifier
`unknown` cannot override an earlier `ok`, and it never suppresses. The `subresult` list,
and a first-party check of the rate limit and the risky-credit rule, stay open in
research/ROADMAP.

## Sources
- https://raw.githubusercontent.com/centminmod/validate-emails/master/readme.md — opened 2026-12-31 (API rate-limit table, MillionVerifier support quotes, Yahoo `unknown` case, quality classifications, `subresult: "dns_error"` example, PAYG price tables refreshed 2026-06-24)
- https://registry.npmjs.org/@activepieces/piece-millionverifier/-/piece-millionverifier-0.2.2.tgz — opened 2026-12-31 (`src/index.js`: result columns, no `quality` / `subresult` enum)
- https://registry.npmjs.org/@pipeworx/mcp-millionverifier/-/mcp-millionverifier-0.2.2.tgz — opened 2026-12-31 (`lib/index.js`: single-verify wrapper, gateway 429 handling only)
- https://registry.npmjs.org/-/v1/search?text=millionverifier — opened 2026-12-31 (package dates)
- https://help.millionverifier.com/email-verification/email-verification-results, https://leadmagic.io/blog/does-millionverifier-charge-for-catch-all — search summary, not opened (Good / Bad / Risky buckets; risky not charged on the API)
- https://www.zerobounce.net/docs/email-validation-api-quickstart/v2-status-codes — search summary, not opened (`ai_agent_mailbox`: an AI-agent-managed mailbox, "Safe to email" under `valid`; the catch-all variant cannot confirm the mailbox exists)
- developer.millionverifier.com, help.millionverifier.com, www.zerobounce.net, api-docs.icypeas.com, docs.bounceban.com, neverbounce.com, jentic.com, martechedge.com — not reachable from the run environment 2026-12-31, not used
