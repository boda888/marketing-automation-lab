# R3 · ZeroBounce greylist / batch error shapes and Icypeas' current OpenAPI (2026-12-10)

## Question
Two open R3 points, from new vendor and integration packages published since the last R3
run (2026-11-27): (1) what a ZeroBounce verdict that is **not** a verdict looks like today —
greylisting, timeouts, per-address batch errors — and what the vendor's own n8n node and MCP
server do with them; (2) what Icypeas' current OpenAPI says about statuses, billing and the
webhook signature (open since 2026-10-24: "is `DEBITED_NOT_FOUND` charged?", "webhook
signature header / payload").

## Findings
Method: vendor docs hosts were unreachable again (developer.millionverifier.com: ENOTFOUND;
docs.zerobounce.net, api-doc.icypeas.com, prospeo.io, findymail.com, developers.neverbounce.com
and trestleiq.com refused by the session's network policy). Four npm packages were downloaded
from registry.npmjs.org and read, not executed. Nothing was called against a live API.

**ZeroBounce SDK `@zerobounce/zero-bounce-sdk` 5.1.1 (vendor, 2026-12-03; last read 4.0.0):**
- `status` set unchanged: `valid`, `invalid`, `catch-all`, `unknown`, `spamtrap`, `abuse`,
  `do_not_mail` and `""`. The sub-status list now types `alias_address`,
  `leading_period_removed` and `ai_agent_mailbox` next to `accept_all`, `gold`,
  `role_based_catch_all` etc. The package does not say which `status` `ai_agent_mailbox`
  comes with or what it means beyond the name.
- **Greylisting is a non-answer, not `unknown`, when you ask for re-processing.** Validate
  takes `greylist_processing` ("re-processes a greylisted address instead of returning
  unknown") and `callback_url` (only with it). While the retry runs, the API answers with a
  body whose only key is `Message` — no `address`, no `status`; the README says to call again
  in about 30 minutes. The SDK rejects any other validate answer that lacks `address` or
  `status` as a `ZBApiError`.
- `timeout` is whole seconds 3–60 for one address, 10–120 for a whole `validatebatch`; "if
  exceeded, API may return unknown/greylisted".
- `domain_info` adds `domain_website_exists` (`"true"` / `"false"` / `"unchecked"`), WHOIS
  `domain_registrant_company_name` and `domain_detected_services`; with `await` it waits for
  them, up to ~30 s longer (keep the HTTP timeout ≥ 60 s). `verify_plus` is a flag on
  validate and batch whose meaning the package does not describe.
- `getcredits`: `Credits` is a string (or integer) and `"-1"` means an invalid key.
- Bulk v2: `allow_phase_2` on send-file, `file_phase_2_status` on status, `download_type`
  `phase_1` / `phase_2` / `combined` on get-file. A get-file that answers JSON instead of a
  CSV — "even on HTTP 200" — is an error, not a result.

**ZeroBounce n8n node `@zerobounce/n8n-nodes-zerobounce` 1.1.7 (vendor, 2026-11-02), source read:**
- Single validate throws only when the body has an `error` key; a greylist `Message`-only
  body is passed on as an item with no `status`.
- Batch validate: ≤ 200 addresses per call; with "Combine items" off and more than 5 input
  items it throws "Exceeded maximum number of batches (5)"; with it on, addresses are
  deduped across items. The response's `errors[]` (per-address failures) throw only when the
  first entry is for `"All"`; otherwise, with "Split items" on (the default), **error entries
  are emitted as ordinary output items after the results** — items without `status`. A
  downstream IF on `status != "invalid"` lets them through as if they were checked.

**ZeroBounce MCP `@zerobounce/mcp` 0.8.0 (vendor, 2026-12-03; last read 0.3.1):** 50 tools
(75 with a Warmup key), names and annotations identical to the hosted `mcp.zerobounce.net`
(OAuth; per connection 300 requests and 60 credit-spending tool calls per minute). Each tool
description marks `CREDITS:` or `WRITE:`; deletes carry `destructiveHint`. `returnUrl` on bulk
uploads must be HTTPS on a public host, port 443, no credentials. The sandbox addresses
(`valid@example.com`, `greylisted@example.com`, …) do not spend credits.

**Icypeas OpenAPI as embedded in `@corsair-dev/icypeas` 0.1.0 (third party, 2026-12-08; the
package states `source: https://api-doc.icypeas.com/openapi.json`, `fetched: 2026-12-08`):**
- 21 operations. New since the 2026-11-27 read: **synchronous** phone search
  `POST /sync/phone-search` (email or LinkedIn URL) and `/sync/bulk-search` (≤ 50 people,
  `type: phone-search`); `success: false` there means "the phone search service was
  unavailable: nothing is charged and you can retry". Free counts `/find-people/count` and
  `/find-companies/count`; `/find-people`, `/find-companies`, scrape and URL-search routes.
- Email search, domain search and verification stay async: `item._id` + `status` ("NONE
  right after creation. See the Result statuses page") — the statuses page itself is not in
  the spec, so the billing meaning of `DEBITED_NOT_FOUND` is **still unconfirmed**.
- Bulk progress (`/search-files/read`) counts per file: `found`, `done`, `aborted`,
  **`credits-missing`** ("cancelled by the system because you do not have enough credits"),
  `in-progress`, `bad-input`, `total`, `finished`. Bulk options: `webhookUrlItem`,
  `webhookUrlBulkDone`, `externalIds` (same length as `data`, uniqueness not checked),
  `includeResultsInWebhook` (warning for > 1,000 rows: large POST bodies).
- Webhook as the package verifies it: JSON body `{signature, timestamp, data}`; `signature`
  is 40 hex chars = HMAC-SHA1 keyed with the account's webhook secret over
  `lowercase(path + timestamp)`, `path` being a second configured value; `timestamp` ISO
  with offset; compared in constant time; mismatch → 401. Item events carry
  `data._id` / `status` / `user`, bulk-done events `data.file` / `total` / `done`. The
  package checks no timestamp age, so replays are not rejected by it.
- Its retry policy: 429 retried up to 3× honouring `Retry-After` at the HTTP layer; 5xx
  retried only for GET or routes it classes as read — and it classes the credit-spending
  `/email-verification` as `read`.

## Apply
- ZeroBounce in n8n / Clay HTTP: turn on `greylist_processing` and treat a `Message`-only
  answer as **pending** (re-check in ~30 min or via `callback_url`), never as a result; in
  the official n8n node, put an IF "`status` exists" right after Validate Batch, and route the
  error items (address + `error`) to a re-check branch instead of the send list.
- Keep ZeroBounce batch calls ≤ 200 addresses and set its `timeout` (10–120 s) below the
  n8n HTTP node timeout, so a slow batch returns `unknown` instead of an n8n error that hides
  which addresses were checked.
- Icypeas phone finding is now synchronous: one HTTP node per row with `success: false` →
  retry later (not charged) — no webhook plumbing needed for phones.
- Icypeas bulk files: after each run, read `/search-files/read` and alert when
  `credits-missing` > 0 — those rows were silently cancelled, not "not found".
- Before trusting `ai_agent_mailbox` addresses as people, check a sample by hand; the lab
  holds them back until ZeroBounce documents the sub-status.

## Lab impact
04: add a ZeroBounce response mapper that refuses non-verdicts (Message-only greylist body →
pending, batch `errors[]` entries → not checked, `"All"` error → raises, mismatched
`address` → raises) and holds `valid` + `ai_agent_mailbox` back from `verified`. Later: an
Icypeas webhook verifier (HMAC-SHA1 over path + timestamp, plus an age window the
third-party implementation lacks) and a bulk-progress check that reports `credits-missing`.

## Sources
- https://registry.npmjs.org/@zerobounce/zero-bounce-sdk/-/zero-bounce-sdk-5.1.1.tgz — opened (README, `zeroBounceSDK.d.ts`) 2026-12-10
- https://registry.npmjs.org/@zerobounce/n8n-nodes-zerobounce/-/n8n-nodes-zerobounce-1.1.7.tgz — opened (`dist/nodes/ZeroBounce/handlers/validation.handler.js`) 2026-12-10
- https://registry.npmjs.org/@zerobounce/mcp/-/mcp-0.8.0.tgz — opened (README) 2026-12-10
- https://registry.npmjs.org/@corsair-dev/icypeas/-/icypeas-0.1.0.tgz — opened (`dist/index.js` embedded OpenAPI + webhook verifier, `dist/webhooks/index.d.ts`, README) 2026-12-10
- https://registry.npmjs.org/-/v1/search (queries millionverifier, icypeas, trestle phone, prospeo, findymail, zerobounce, neverbounce) — opened 2026-12-10
- developer.millionverifier.com (ENOTFOUND), docs.zerobounce.net, api-doc.icypeas.com, prospeo.io, findymail.com, developers.neverbounce.com, trestleiq.com — not reachable from the run environment 2026-12-10, not used
