# R6 · Aircall: shared rate limit, webhook auto-disable, `/dial` vs `/calls` (2026-12-22)

## Question
Open R6 item from 2026-12-03: what is Aircall's numeric API rate limit and is it per key or
per company; what happens to a webhook whose endpoint keeps failing (retries, auto-disable,
re-enable); and does `POST /users/{id}/dial` place a call or only pre-fill the rep's app?

## Findings
Method: developer.aircall.io, ecfr.gov, law.cornell.edu, ICO, Retell / Vapi / ElevenLabs
pricing pages were all refused by the run's network policy again (proxy 403 / ENOTFOUND,
2026-12-22). Only GitHub raw and npm answered. GitHub code search for Aircall's own header
names (`X-AircallApi-Remaining`, 13 hits) led to open-source integrations whose comments
**quote the Aircall reference verbatim**; I opened five of them (list below). These are
third-party readings of vendor docs, not the docs; nothing was called live.

**Rate limit — 120 requests / minute, but two vendor pages disagree on the scope.**
- The API reference's rate-limiting section, as quoted in w6w's health check: *"Aircall
  limits the number of requests to its Public API to 120 requests per minute per company.
  The following headers are available in API headers' responses when the rate limit has
  been reached"* → `X-AircallApi-Limit`, `X-AircallApi-Remaining`, `X-AircallApi-Reset`
  ("Timestamp when the counter will be reset", format unstated). The same author notes the
  headers may appear **only once you are at the limit**, so absence is not headroom. A
  hyreflow playbook repeats "120 req/min/company".
- A web-search summary of Aircall's *best-practices* page says "120 requests per minute per
  API key or OAuth token, and exceeding it blocks access for 60 seconds" (page not opened —
  the lab's 14 client was written from that same summary on 2026-12-03).
- Clients disagree on 429 handling: Corsair retries a 429 three times honouring
  `Retry-After` (≤ 60 s backoff); Airbyte's connector waits until `X-AircallApi-Reset` and
  also retries 500 / 502 / 503 / 504 that way.
- Safe reading until the reference is opened: **one 120 / min budget per Aircall company,
  shared with every integration on the account** (CRM native app, n8n, Clay, the lab) —
  per-key pacing at 0.5 s can still hit 429 when another integration is busy.

**Webhooks — at-least-once, 5 s timeout, disabled after 50 failures, self-healing for 12 h.**
Hookdeck's provider file (verbatim from the Aircall reference, checked by its authors
2026-08-14) and opendesk's phone contract agree:
- A delivery times out after **5 seconds**; non-2xx or timeout is a failure.
- "An event will be delivered at least once, if generated, but events might not be delivered
  in a specific sequence/order" — upsert on `call.id`, several events fire per call.
- A failing event is retried **up to 50 times**, then the webhook is **disabled** (dashboard
  notification). Failed events keep being retried **for up to 12 hours**, and a success in
  that window **re-enables** it automatically. After that, re-enable with
  `PUT /v1/webhooks/{id}` `active: true` — but a PUT **without `events` resets the hook to
  all ~67–90 events** unless `events` (or `events_action=add|remove`) is sent.
- Auth is **not HMAC**: the body's top-level `token` (issued once by `POST /v1/webhooks`,
  no rotate endpoint) is compared with the stored one. `timestamp` in the envelope
  `{resource, event, timestamp, token, data}` is unsigned — no replay protection. No static
  IPs to allow-list. Max 100 webhooks per company; omitting `events` on create subscribes to
  everything. `user.closed.v2` fires twice when substatus is on (not a duplicate).
- `GET /v1/webhooks` returns every hook's `token` in plaintext — strip it before logging.

**`/dial` vs `/calls` — only one of them rings a phone.** w6w's README (from the reference):
- `POST /v1/users/{id}/calls` **starts the call** (rings the rep's app, bills minutes; not
  idempotent; needs an active Number assigned to the user).
- `POST /v1/users/{id}/dial` `{to}` **only pre-fills the rep's dialler** and lets them pick the
  line (safe to repeat).
- Both answer **405 when the user is unavailable or already on a call** (pace-ai maps it to
  "user unavailable or already on a call"; 400 = number rejected), both work only in the
  **Workspace desktop app**, and neither exists on `/v2` — user *reads* moved to v2,
  `/dial`, `/calls`, availability stay on v1.
- Availability before dialling: `GET /v1/users/{id}/availability` →
  `available / offline / do_not_disturb / in_call / after_call_work`
  (`availability_status` on the user object is only working hours).

**Power Dialer** (Airbyte connector, live-checked by its authors 2026-11-13): at most one
active campaign per user; deleting it deletes its numbers; `…/dialer_campaign/phone_numbers`
ignores paging and returns the whole list; a user with no active campaign answers **404
`{"message": "NOT_FOUND"}`**; `number` comes **without the leading `+`** and `number_id` as an
integer. What Power Dialer does with a number already `called` is still not documented
anywhere I could reach. List endpoints stop at 10,000 results (page 201 → 400) — read call
history in date windows.

Compliance (FCC 24-17 / 47 CFR 64.1200, UK PECR) still not opened: ecfr.gov,
law.cornell.edu, legislation.gov.uk and ico.org.uk refused on 2026-12-22.

## Apply
- Budget Aircall at **~100 req/min for everything together** and give the n8n flows a
  shared counter (or one queue workflow) instead of per-workflow Wait nodes — a native CRM
  integration on the same Aircall account draws from the same 120. On 429 wait until
  `X-AircallApi-Reset` / `Retry-After`, never a tight retry loop.
- Aircall → n8n Webhook node: set **Respond: Immediately** (200 before any CRM / sequencer
  call), dedupe on `call.id + event`, and check the body `token` in an IF / Code node. A
  workflow that answers 4xx/5xx or runs > 5 s for an hour can burn the 50 retries and
  silently switch the webhook off.
- Add a daily n8n check `GET /v1/webhooks` → alert if any hook has `active: false` (drop the
  `token` field before the Slack / Telegram message). To re-enable, PUT `active: true`
  **together with the same `events` list**.
- "Call this lead" buttons in a CRM / Clay: use `/dial` (pre-fill, rep confirms) rather than
  `/calls` (rings immediately, bills); check `/availability` first or treat 405 as "rep busy
  — retry later", not as an error.

## Lab impact
14 calls: `calls.aircall` docstring and pacing assume a per-key limit from a search summary;
the reference (as quoted) says per company — treat the budget as shared (configurable
headroom below 120) and also honour `X-AircallApi-Reset`. The Aircall intake route answers
**409** for a claimed AI-voice attempt and **503** when an intake is not configured: each
counts toward the 50-failure disable, so a claimed event should be accepted (200 +
`deferred`, re-joined later) and an unconfigured intake should return 200 `ignored` once
the token checks out. Added to ROADMAP 14 and `next_steps`. A webhook-health check
(`active: false` → alert, re-enable with the stored events list) fits the queue sync tick.

## Sources
- https://raw.githubusercontent.com/w6w-io/w6w-apps/HEAD/apps/aircall/health/quota.ts — opened 2026-12-22 (quotes the rate-limit section)
- https://raw.githubusercontent.com/w6w-io/w6w-apps/HEAD/apps/aircall/README.md — opened 2026-12-22 (`/dial` vs `/calls`, 405, v1/v2 split, webhook auto-deactivation, 100 hooks)
- https://raw.githubusercontent.com/w6w-io/w6w-apps/HEAD/apps/aircall/lib/client.ts — opened 2026-12-22 (webhook `token` in list reads, v2 users)
- https://raw.githubusercontent.com/hookdeck/webhook-skills/HEAD/providers/aircall.yaml — opened 2026-12-22 (token auth, 5 s timeout, 50 retries → disabled, 12 h re-enable, events)
- https://raw.githubusercontent.com/useopendesk/opendesk/HEAD/contracts/phone.md — opened 2026-12-22 (5 s / 50 retries / disable, corroboration)
- https://raw.githubusercontent.com/airbytehq/airbyte/HEAD/airbyte-integrations/connectors/source-aircall/AGENTS.md — opened 2026-12-22 (10k cap, 429 / 5xx handling, Power Dialer 404 and number format)
- https://raw.githubusercontent.com/corsairdev/corsair/HEAD/packages/aircall/client.ts — opened 2026-12-22 (429 retry ×3 with `Retry-After`)
- https://raw.githubusercontent.com/solomonsnow44/pace-ai/HEAD/src/server/aircallDial.js — opened 2026-12-22 (405 / 400 on `/dial`)
- https://raw.githubusercontent.com/automindz-solutions/hyreflow-plugins/HEAD/hyreflow/skills/hyreflow-recruit/provider-playbooks/aircall.md — opened 2026-12-22 (120 req/min/company)
- https://developer.aircall.io/docs/best-practices — search summary, not opened (per key / OAuth token, 60 s block)
- https://hookdeck.com/webhooks/platforms/guide-to-aircall-webhooks-features-and-best-practices — search summary, not opened
