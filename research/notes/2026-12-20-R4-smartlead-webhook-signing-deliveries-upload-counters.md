# R4 · Smartlead webhook signing, delivery log, event names and upload counters (2026-12-20)

## Question
Three open R4 points about Smartlead. They have been open since 2026-10-25 because
api.smartlead.ai and helpcenter.smartlead.ai are blocked from the run environment.
(1) Does Smartlead sign webhooks, and how? (HMAC header, Standard Webhooks, JWT or a payload
`secret_key`.) (2) What are the real event names (`EMAIL_REPLY` or `EMAIL_REPLIED`,
`EMAIL_BOUNCE` or `EMAIL_BOUNCED`), and is there an event id to dedupe on? (3) Upload `settings`
ignore_* defaults and the per-call lead limit. Side question: can a receiver see failed
deliveries and retries without opening the Smartlead UI?

## Findings
Method: api.smartlead.ai, helpcenter.smartlead.ai, docs.corsair.dev, developer.lemlist.com and
instantly.ai were refused again by the session's network policy. Instead I read the
`@corsair-dev/smartlead` 0.1.0 tarball (Apache-2.0, published 2026-12-08, 210 operations).
I also read its source on GitHub (`corsairdev/corsair`, `packages/smartlead/webhooks/index.ts`
and `reference.test.ts`) and the Standard Webhooks spec. Nothing was executed or called live.
Corsair is a **third party**, not Smartlead. Its endpoint schemas carry long doc-style
descriptions, and its scripts include a `test:live` suite, but the run could not open the Smartlead
page behind any of them. Treat every point below as "from a maintained third-party spec" until
someone checks it against one real delivery.

**1. Signing: Standard Webhooks, opt-in per webhook, or JWT. Never both.**
- `POST /webhook/{webhook_id}/signing-secret` turns signing on and returns `signing_secret`.
  Optional `signing_secret` lets you bring your own: `whsec_` + standard base64 that decodes to
  24–64 bytes. `?rotate=true` replaces an existing secret; without it, an existing secret →
  **409**. `DELETE` on the same path turns signing off.
- "A webhook uses either a signing secret or JWT, never both." `replace_other_method: true`
  switches from JWT to the secret in one call; without it → 409 `AUTH_METHOD_CONFLICT`. The
  response also carries `jwt_enabled`. The JWT variant's claims are not described anywhere I
  could open.
- Corsair's verifier follows the Standard Webhooks spec exactly:
  - headers: `webhook-id`, `webhook-timestamp` (unix seconds, digits only), `webhook-signature`;
  - signed content: `` `${webhook-id}.${webhook-timestamp}.${rawBody}` ``;
  - HMAC-SHA256 keyed with the base64-decoded part after `whsec_`;
  - `webhook-signature` is a space-separated list of `v1,<base64>`. Any one match passes, which
    is how a rotation can run with zero downtime (spec §"Signature scheme");
  - **±300 s** timestamp tolerance, constant-time compare; a stale delivery → 401.
- The spec says verification needs the **raw body bytes**. Re-serialised JSON breaks the
  signature. Its `webhook-id` "remains the same no matter how many times a webhook that has
  failed is retried" and is meant as the idempotency key.
- Signing is **off until you call the endpoint**. An old webhook keeps arriving unsigned, so
  the existing path-token defence stays necessary for webhooks nobody has migrated.
- `POST /webhook/{id}/test` sends one sample event and returns `delivered` and **`signed`**.
  That gives a cheap check that signing is really on before the receiver starts rejecting
  unsigned calls. `EMAIL_ACCOUNT_DISCONNECTED` / `LINKEDIN_DISCONNECTED` have no sample.

**2. Event names: the create-webhook enum settles the spelling.**
- `event_types` enum (14): `EMAIL_SENT`, `FIRST_EMAIL_SENT`, `EMAIL_OPEN`, `EMAIL_LINK_CLICK`,
  **`EMAIL_REPLY`**, `LEAD_UNSUBSCRIBED`, `LEAD_CATEGORY_UPDATED`, `EMAIL_ACCOUNT_DISCONNECTED`,
  `LINKEDIN_DISCONNECTED`, **`EMAIL_BOUNCE`**, `CAMPAIGN_STATUS_CHANGED`, `UNTRACKED_REPLIES`,
  `MANUAL_STEP_REACHED`, `MANUAL_REPLY_SENT`. `GET /webhook-event-types` lists them live.
- `EMAIL_REPLIED` / `EMAIL_BOUNCED` appear in neither the enum nor the 12 webhook handlers.
  They look like a doc example typo that a community n8n node copied (R4 2026-11-29). An
  intake that knows only `EMAIL_BOUNCED` treats every real bounce as an unknown event.
- Common payload fields in Corsair's schema: `event_type`, `webhook_id`, `campaign_id`,
  **`event_id`** (string), `campaign_name`, `sequence_number`, **`is_test`**, `time_sent`,
  `message_id`. Lead / reply fields are not modelled; they stay as the third-party skeleton in
  the 2026-11-29 note.
- `LEAD_CATEGORY_UPDATED` webhooks can be scoped to category names (`categories`). An unknown
  name → 400 `Invalid category - `.

**3. Delivery log and retries: readable over the API.**
- `GET /webhook/{id}/deliveries?status=pending|succeeded|failed|skipped`: 30-day window, cursor
  paging, ≤ 100 per page. Each row has `event_id`, `event_type`, `campaign_id`, `status`,
  **`attempt_count`**, `last_status_code`, `last_error_code`, `last_duration_ms`,
  **`next_attempt_at`**, `created_at`, `succeeded_at`. So Smartlead retries, and you can see
  the schedule per delivery. The retry count and spacing are not given.
- `GET /webhook-event-logs?start_date&end_date`: account-wide, **no further back than 72 h**
  (older → 400), 100 per page, `activity_log` per event with HTTP status / `isSuccess` per webhook.
- `POST /campaigns/{id}/webhooks/retrigger-failed-events {fromTime, toTime}` replays failures
  (already in the 2026-10-25 note).

**4. Lead upload: defaults and counters.**
- `POST /campaigns/{id}/leads`: `lead_list` **up to 1,000 per request**. The 400 in STACK.md
  came from a search summary. ≤ 200 `custom_fields` per lead.
- `settings`: `ignore_global_block_list`, `ignore_unsubscribe_list`,
  `ignore_duplicate_leads_in_other_campaign`, `ignore_community_bounce_list`, all documented
  "default: false". `return_lead_ids` (default false) adds `emailToLeadIdMap` with
  `newlyAddedLeads` / `existingLeads` / `existingLeadsInOtherCampaigns` (email → lead id).
- Response counters: `upload_count`, `total_leads`, `already_added_to_campaign`,
  `duplicate_count`, `invalid_email_count` + `invalid_emails`, `block_count` + `blocked_emails`,
  `unsubscribed_leads`, `bounce_count`, `skipped_in_other_campaign_count`,
  **`is_lead_limit_exhausted`**, **`lead_import_stopped_count`**, `warnings`. A plan's lead
  limit can stop an import part-way while the call still returns `ok`.

**5. Campaign settings practitioners ask about** (from the update-settings schema):
- `auto_pause_domain_leads_on_reply`: a reply pauses the other leads in the campaign with the
  same company domain. Free-mail domains are never matched; out-of-office replies never pause
  the company. Category-scoped via `auto_pause_domain_leads_reply_categories`.
- `out_of_office_detection_settings`: `ignoreOOOasReply`, `autoReactivateOOO`,
  `reactivateOOOwithDelay` (days), `autoCategorizeOOO`. Also `bounce_autopause_threshold`
  and `domain_level_rate_limit`.
- Corsair's client retries 429 using `Retry-After`, otherwise with exponential backoff. It
  retries 5xx only on reads; writes are never retried. No numeric rate limit appears in the
  package (the 200 / min and 60 / min figures in STACK.md are still a search summary).

## Apply
- **Turn on signing for every Smartlead webhook that feeds n8n / your CRM.** Call
  `POST /webhook/{id}/signing-secret` once per webhook, store the `whsec_…` value as an n8n
  credential, then call `/webhook/{id}/test` and check `signed: true`. Verify on the **raw
  body** (n8n Webhook node with raw body on, or the lab's FastAPI intake), not on parsed JSON.
- **Dedupe on `webhook-id` / `event_id`**, not campaign + lead + timestamp. Drop `is_test: true`
  events before they reach routing or the CRM.
- **Fix the event names** in any n8n Switch: `EMAIL_REPLY` and `EMAIL_BOUNCE`. Subscribe to
  `EMAIL_ACCOUNT_DISCONNECTED` and route it to an ops alert, not to lead handling.
- **A daily watchdog without the UI:** for each webhook, read
  `/webhook/{id}/deliveries?status=failed`, alert on the count, then retrigger the window.
  Also alert on rows whose `attempt_count` keeps growing.
- **Check upload responses**, not only HTTP 200. Alert when `is_lead_limit_exhausted` is true
  or `lead_import_stopped_count > 0`. Pass `return_lead_ids: true` so the lead ids are saved
  without a second lookup.

## Lab impact
- 07 reply routing: `EMAIL_BOUNCE`, `UNTRACKED_REPLIES`, `MANUAL_REPLY_SENT`,
  `MANUAL_STEP_REACHED`, `CAMPAIGN_STATUS_CHANGED`, `FIRST_EMAIL_SENT` mapped (bounce → bounce,
  disconnects → sender alert, the rest → ignored). Add a Standard Webhooks verifier
  (raw body, `whsec_` key 24–64 bytes, ±300 s, space-separated `v1,` list) as Smartlead's
  primary auth, with the path token kept for unsigned webhooks. Use `webhook-id` / `event_id` as
  the event key when present and drop `is_test`.
- 06 sequencer sync: Smartlead push report maps the upload counters, with
  `is_lead_limit_exhausted` / `lead_import_stopped_count` as a partial push, and asks for
  `return_lead_ids`. Per-call cap 1,000.
- 09 reliability: the watchdog reads Smartlead `deliveries?status=failed` per webhook next to
  Instantly's webhook status.

## Sources
- https://registry.npmjs.org/@corsair-dev/smartlead/-/smartlead-0.1.0.tgz (README, `dist/index.js`: webhook / campaign / lead endpoint schemas, webhook verifier, error handlers) — opened 2026-12-20
- https://raw.githubusercontent.com/corsairdev/corsair/main/packages/smartlead/webhooks/index.ts — opened 2026-12-20
- https://raw.githubusercontent.com/corsairdev/corsair/main/packages/smartlead/reference.test.ts and `docs-examples.test.ts` (same folder) — opened 2026-12-20
- https://raw.githubusercontent.com/standard-webhooks/standard-webhooks/main/spec/standard-webhooks.md — opened 2026-12-20
- not reachable 2026-12-20 (proxy 403): api.smartlead.ai, helpcenter.smartlead.ai, docs.corsair.dev, developer.lemlist.com, www.lemlist.com, instantly.ai
