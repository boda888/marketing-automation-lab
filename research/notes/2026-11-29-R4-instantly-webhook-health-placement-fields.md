# R4 · Instantly webhook health, placement / warm-up fields, Smartlead event names (2026-11-29)

## Question
1. Instantly: does a failing webhook get retried before it is auto-disabled, and how can a
   pipeline see that it was disabled? What does a `reply_received` payload carry?
2. Instantly placement tests and warm-up: which numbers come back per provider, and can
   "warm-up days" be read from the API instead of a spreadsheet date?
3. Smartlead: which webhook event name is real (`EMAIL_REPLY` vs `EMAIL_REPLIED`), and is
   there any authenticity mechanism?

Vendor hosts (api.smartlead.ai, helpcenter.smartlead.ai, developer.instantly.ai,
instantly.ai, hookdeck.com) did not resolve from this session (DNS-blocked, 2026-11-29), so
facts come from npm packages that were downloaded and read. The key new source is
**`@instantlyai/sdk` 1.0.0-beta.1** (published 2026-08-27, author "Instantly", "Official
TypeScript SDK", OpenAPI-generated from the API v2 document 2.0.0) — first-party schema text,
the closest thing to the API reference this lab has been able to read.

## Findings

**1. Instantly webhooks — retries exist, disable is visible, payload fields (official SDK)**
- Subscription: `POST /api/v2/webhooks` `{target_hook_url, event_type, campaign?, name?,
  custom_interest_value?, headers?}`. One `event_type` per hook, or `all_events` ("including
  custom label events"); `campaign: null` = whole workspace. Event types in the SDK enum:
  `email_sent`, `email_opened`, `email_link_clicked`, `reply_received`, `email_bounced`,
  `lead_unsubscribed`, `campaign_completed`, `account_error`, `lead_neutral`,
  `lead_interested`, `lead_not_interested`, `lead_meeting_booked`, `lead_meeting_completed`,
  `lead_closed`, `lead_out_of_office`, `lead_wrong_person`, `lead_no_show`,
  `supersearch_enrichment_completed`. `GET /api/v2/webhooks/event-types` lists them plus the
  workspace's custom labels.
- **`headers`**: "Optional HTTP headers to include when delivering webhook payloads
  (key-value pairs)". Instantly still signs nothing, but a receiver *can* authenticate it: set
  a long random `X-Webhook-Secret` header on create and compare it in constant time. This
  corrects the 2026-11-05 note's "Instantly has no secret — use a path token only".
- **Health on the webhook object**: `status` — "1 = active, -1 = error (disabled due to
  delivery failures)" — and `timestamp_error` ("when webhook was disabled due to delivery
  failures"). So a watchdog can poll `GET /api/v2/webhooks` and alert on `status == -1`
  instead of noticing that replies stopped. Recovery: `POST /api/v2/webhooks/{id}/resume`
  ("Resume a webhook that was disabled due to repeated delivery failures");
  `POST /api/v2/webhooks/{id}/test` sends a test payload.
- **Retries before disable — yes**: each delivery record (`GET /api/v2/webhook-events`,
  filters `success`, `from`, `to`, `search`) has `success`, `retry_count`, `will_retry`,
  `timestamp_next_retry`, `retry_group_id`, `retry_successful`, `status_code`,
  `error_message`, `response_time_ms`, `lead_email` and the `payload` that was sent.
  `/webhook-events/summary` and `/summary-by-date` give total / successful / failed counts and
  rates. The **retry count, schedule and the failure threshold that flips `status` to -1 are
  not in the schema** (search summary of a third-party guide: retried, threshold
  undocumented).
- **No event id in the payload**: `retry_group_id` groups attempts of one delivery in the log,
  but the payload itself is untyped (`payload: {[key]: any}`) in the official SDK.
- **`reply_received` payload** (third-party `@corsair-dev/instantly` 0.1.0, 2026-10-29, a zod
  schema citing Instantly's "payload guide" — not first-party): `event_type`, `timestamp`,
  `workspace`, `campaign_id`, `campaign_name`, `lead_email`, `email_account` (the sending
  mailbox), `step`, `variant`, `is_first`, `email_id`, `email_subject`, `email_text`,
  `email_html`, `unibox_url`, `reply_subject`, `reply_text_snippet`, `reply_text`,
  `reply_html`. Two quirks it encodes: clicks arrive as `email_link_clicked` *or*
  `link_clicked`, and `auto_reply_received` exists in the payload guide but cannot be
  subscribed to alone — it only arrives on an `all_events` hook.

**2. Placement tests and warm-up (official SDK)**
- Per-recipient rows: `GET /api/v2/inbox-placement-analytics` → `test_id`, `record_type`
  (1 = sent, 2 = received), `is_spam`, `has_category` (Promotions / Social …), `sender_email`,
  `sender_esp`, `recipient_email`, `recipient_esp`, `recipient_geo`, `recipient_type`,
  `spf_pass` / `dkim_pass` / `dmarc_pass`, `smtp_ip_blacklist_report`,
  `authentication_failure_results` (raw `authentication_results`, `dkim_signature`,
  `received_spf`). The spam / auth fields are "only present when record_type is 2
  (received)"; `null` = "not determined".
- Aggregates: `/inbox-placement-analytics/stats-by-test-id` → `count`, `spam_count` /
  `spam_percent`, `inbox_count` / `inbox_percent`, `category_count` / `category_percent`
  (filterable by `recipient_esp`, `recipient_geo`, `recipient_type`);
  `/stats-by-date` → `sent_count`, `received_count`, `spam_count`, `inbox_count`,
  `category_count`. **There is no "missing" field** — missing has to be computed as
  `sent_count − received_count`, and a percent from stats-by-test-id is over *received*
  rows, not over sent.
- ESP / geo codes are bare integers in the schema (ESP 1, 2, 8, 12, 13; geo 1–4; type 1–2);
  their names come from `GET /inbox-placement-tests/email-service-provider-options`
  (`region`, `sub_region`, `type`, `esp` strings). Do not hard-code "1 = Google" from memory.
- Also `/inbox-placement-blacklist-and-spam-assassin-reports` (blacklist + SpamAssassin per
  test) and `/inbox-placement-analytics/deliverability-insights` (period vs previous period).
- Warm-up: `POST /accounts/warmup-analytics {emails}` → per e-mail per date `sent`,
  `received`, `landed_inbox`, `landed_spam`, and an aggregate with `health_score` +
  `health_score_label`. The account object carries **`timestamp_warmup_start`**,
  `warmup_status` (0, 1, -1, -2, -3 — values unnamed in the schema), `stat_warmup_score`,
  `enable_slow_ramp`, `setup_pending`. So "warm-up days" can be computed from the API.
  Health-score numbers are still Instantly's warm-up pool, not prospects' filters (16 Nov note).
- **Pre-warmed mailboxes are a real Instantly product** (answers half of the 16 Nov open
  question): DFY order `order_type` `dfy` | `pre_warmed_up` | `extra_accounts`; pre-warmed
  domains come from `GET /dfy-email-account-orders/domains/pre-warmed-up-list` ("an empty list
  is not a bug … no pre-warmed domains at the moment, don't retry right away"). Provider
  limits stated in the endpoint description: Google and "AirMail" up to **5 mailboxes per
  domain**, per-mailbox monthly pricing; Microsoft **50–100 mailboxes per new domain**,
  per-domain pricing, no extra-account orders; new DFY domains only `.com` / `.org`; trademark
  domains refused. Prices are not in the SDK. Zapmail's pre-warmed claim stays unconfirmed.

**3. Smartlead event names and authenticity**
- The name split is inside Smartlead's own documentation: the unofficial `smartleadai-mcp`
  0.2.0 (2026-08-14; 152 tools generated from Smartlead's doc parameter metadata, `docUrl`
  per tool) carries, for `POST /webhook/create`, an `event_type_map` description listing
  `EMAIL_SENT`, `FIRST_EMAIL_SENT`, `EMAIL_OPEN`, `EMAIL_LINK_CLICK`, `EMAIL_REPLY`,
  `EMAIL_BOUNCE` … and, in the same tool, an `event_types` example with `EMAIL_OPENED`,
  `EMAIL_REPLIED`, `EMAIL_CLICKED`, `EMAIL_BOUNCED`, `LEAD_UNSUBSCRIBED`. Integrations follow
  either: `@automateitplease/n8n-nodes-smartlead` 1.0.4 (2026-04) subscribes with
  `EMAIL_REPLIED`; the OpenClaw relay `@jzakirov/smartlead` 0.3.2 (2026-03) and Activepieces
  accept `EMAIL_REPLY`. Conclusion: accept both spellings (the lab's 07 intake already does)
  and add `FIRST_EMAIL_SENT` / `EMAIL_BOUNCE` / `EMAIL_BOUNCED`.
- Reply payload fields seen by the OpenClaw relay (third-party): `sl_email_lead_id` (use for
  message-history) vs `sl_email_lead_map_id` (different id), `leadCorrespondence.targetLeadEmail`
  (who was e-mailed) vs `leadCorrespondence.replyReceivedFrom` (who actually replied — a
  colleague or forward can differ), `preview_text`, `message_id`, `stats_id` (its dedupe key
  when present), `secret_key` in the body.
- Signing (search summary only, not opened): Smartlead help-centre articles "Secure your
  Smartlead webhooks with signing (HMAC)" and "… with JWT"; HMAC-SHA256 in an
  `X-Smartlead-Signature` header in one page, Standard-Webhooks-style `webhook-id` /
  `webhook-timestamp` / `webhook-signature` in another; one of signing secret or JWT per
  webhook. Not present in the Aug 2026 MCP catalogue or the Mar 2026 official CLI — likely
  new; confirm from one real delivery before relying on it.

## Apply
- **Instantly webhook watchdog (n8n, 3 nodes)**: Schedule (every 15 min) → HTTP Request
  `GET https://api.instantly.ai/api/v2/webhooks` → IF any item `status == -1` → Telegram
  alert with `name`, `timestamp_error`; after fixing the receiver call `POST
  /webhooks/{id}/resume`, then replay the gap from `GET /webhook-events?success=false&from=
  <timestamp_error>`. Replies stop silently otherwise.
- **Authenticate Instantly webhooks**: create them over the API with
  `headers: {"X-Webhook-Secret": "<long random>"}` and check that header in the n8n Webhook
  node (Header Auth credential) — stronger than relying on an unguessable URL alone.
- **Placement test read-out**: report three numbers per provider, not one: inbox % and spam %
  from `stats-by-test-id` (over received) **and** missing = sent − received from
  `stats-by-date`. A test with 20 % missing and "95 % inbox" is not a 95 % test.
- **Warm-up days from the API**: in the "mailbox goes live" gate (16 Nov insight) compute days
  from `timestamp_warmup_start` per account instead of a hand-typed sheet date.
- **Smartlead trigger**: subscribe a test webhook to *both* `EMAIL_REPLY` and `EMAIL_REPLIED`
  once, send yourself a reply, and keep whichever arrives; route on
  `leadCorrespondence.replyReceivedFrom` vs `targetLeadEmail` so a reply from a colleague is
  treated as a referral, not as the lead.

## Lab impact
- 07 reply-routing intake: optional Instantly header-secret auth (constant-time) next to the
  path token; add `FIRST_EMAIL_SENT` / `EMAIL_BOUNCE` / `EMAIL_BOUNCED` and Instantly
  `auto_reply_received` / `link_clicked`; Instantly `lead_email` and `reply_text` move from
  "unconfirmed" to "seen in a third-party schema"; Smartlead responder ≠ target → referral
  hint. (07 next_steps item edited.)
- 09 watchdog input: Instantly webhook `status == -1` / `timestamp_error` as a vendor-side
  silent failure (the existing 09 follow-up item, now with the exact field).
- 02 readiness gate: warm-up days from `timestamp_warmup_start`; placement evidence as
  inbox / spam over received plus missing over sent (02 next_steps item edited).

## Sources
- https://registry.npmjs.org/@instantlyai/sdk/-/sdk-1.0.0-beta.1.tgz — opened 2026-11-29 (`dist/models/index.d.ts`: Webhook, CreateWebhook, WebhookEvent, InboxPlacementAnalytics, GetWarmupAnalytics200Response, Account, DFY order models; `dist/esm/apis/WebhookApi.js`, `WebhookEventApi.js`, `InboxPlacementAnalyticsApi.js`, `InboxPlacementTestApi.js`, `DFYEmailAccountOrderApi.js`: routes and descriptions)
- https://registry.npmjs.org/@corsair-dev/instantly/-/instantly-0.1.0.tgz — opened 2026-11-29 (`dist/webhooks/types.d.ts`: payload schema, event aliases; third-party)
- https://registry.npmjs.org/smartleadai-mcp/-/smartleadai-mcp-0.2.0.tgz — opened 2026-11-29 (webhook create / update tool catalogue generated from Smartlead docs; unofficial)
- https://registry.npmjs.org/@automateitplease/n8n-nodes-smartlead/-/n8n-nodes-smartlead-1.0.4.tgz — opened 2026-11-29 (`SMARTLEAD_WEBHOOK_EVENTS` constants)
- https://registry.npmjs.org/@jzakirov/smartlead/-/smartlead-0.3.2.tgz — opened 2026-11-29 (`index.ts` reply extraction + dedupe key, `skills/smartlead/SKILL.md` payload table; third-party)
- https://registry.npmjs.org/@smartlead/cli/-/cli-0.1.0.tgz — re-opened 2026-11-29 only to check for an event enum / signing (none; already cited 2026-10-25)
- https://helpcenter.smartlead.ai/en/articles/470-secure-your-smartlead-webhooks-with-signing-hmac, https://helpcenter.smartlead.ai/en/articles/481-secure-your-smartlead-webhooks-with-jwt, https://api.smartlead.ai/guides/webhook-integration — search summary, not opened (DNS-blocked)
- https://hookdeck.com/webhooks/platforms/guide-to-instantly-webhooks-features-and-best-practices, https://developer.instantly.ai/api/v2/webhookevent — search summary, not opened (DNS-blocked)
