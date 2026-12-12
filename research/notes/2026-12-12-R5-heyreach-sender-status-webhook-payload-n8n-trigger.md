# R5 · HeyReach sender status, webhook payload and the community n8n trigger (2026-12-12)

## Question
1. What does HeyReach's `GetAccountStatus` answer, and which per-sender limits can a
   watchdog read? (open since 2026-11-30)
2. What does a HeyReach webhook delivery look like: field names, a stable delivery id,
   signing, and does the first-reply event overlap with the every-reply event? (open since
   2026-10-26)
3. Is there a usable HeyReach trigger node for n8n, and what does it get wrong?

## Findings
Method: docs.heyreach.io, www.heyreach.io, outboundsync.com, app.unpkg.com and every
LinkedIn / Expandi / Aimfox / Unipile host still fail from this session (`ENOTFOUND` or proxy
403, 2026-12-12). I read three npm packages instead. All are **third-party** and none is
HeyReach's own code. I read their code and ran none of it:

- `@corsair-dev/heyreach` 0.1.0 (published 2026-12-08). It embeds a 99-operation catalogue
  with JSON schemas per request and response, generated from HeyReach's API reference (the
  README says so; field typos such as `connectioRequestLimit` look copied from upstream).
- `outbound-sdk` 0.25.0 (2026-12-10; R7 2026-12-04 read 0.24.0). Its HeyReach `caveats`
  and `limits` record what its authors saw against **one live workspace on 2026-11-14**.
  They did not check webhook payloads live.
- `@zisenis-digital/n8n-nodes-heyreach` 1.2.7 (2025-10-09). A community node with a
  HeyReach Trigger.

**Sender status and limits (Q1).** `GET /api/public/li_account/GetAccountStatus/{accountId}`
returns `{accountId, status, failureReason, profile {fullName, email, profileUrl},
salesNavigator {authenticated}, recruiter {authenticated}}` (Corsair schema). Corsair's
description says it is "cached for 10 seconds" and should be polled after Connect /
Reconnect / Resync. `status` is a free string. outbound-sdk saw only **`Connected`** and
**`Disconnected`** live and treats anything else as unknown. `failureReason` is the only
issue reported and there is no check time. The account list and `GetById` add
`isActive`, `authIsValid`, `isValidNavigator`, `isValidRecruiter`, `activeCampaigns`,
four cooldowns (`searchCooldown`, `connectionRequestCooldown`, `connectionNoteCooldown`,
`inMailCooldown`) and `accountLimits`. `accountLimits` holds six Limit / Max pairs: follow,
message, InMail, profile view, post like and connection request. The docs do not say which
are daily or what Limit vs Max means (outbound-sdk caveat). outbound-sdk maps
`authIsValid: false` → disconnected, else `isActive` true / false → active / paused.

**Rate limit, new number.** outbound-sdk's live check hit a burst limit **not in the docs**:
429 "Limit is 15 requests per 2 second(s)", well before the documented 300 / min. The docs
name no scope (key, workspace or organization) and no rate-limit headers. The workspace's
n8n / Make / Zapier / MCP keys may share the same budget.

**Webhook events (Q2).** Corsair's `CreateWebhook` enum has **13** event types. The 12 known
since 2026-10-26 plus **`VOICE_NOTE_RECEIVED`**:
`CONNECTION_REQUEST_SENT`, `CONNECTION_REQUEST_ACCEPTED`, `MESSAGE_SENT`,
`MESSAGE_REPLY_RECEIVED`, `INMAIL_SENT`, `INMAIL_REPLY_RECEIVED`, `FOLLOW_SENT`,
`LIKED_POST`, `VIEWED_PROFILE`, `CAMPAIGN_COMPLETED`, `LEAD_TAG_UPDATED`,
`EVERY_MESSAGE_REPLY_RECEIVED`, `VOICE_NOTE_RECEIVED`. One subscription covers one event
type. The create body is `{webhookName, webhookUrl, eventType, campaignIds}` with no
header or secret field, and the update body adds only `isActive`. Reads (`GetWebhookById`,
`GetAllWebhooks`) return `customHeaders [{name, value}]`. So in this schema, custom headers
can be **read but not written** over the API. That contradicts the superagnt wrapper read on
2026-11-30, which sends them on create. outbound-sdk never requests them
(`includeCustomHeaders=false`) because "they can hold a secret".

**Payload skeleton.** outbound-sdk says only the `voice_note_received` payload is
documented, and assumes the other events share its skeleton (lowercase `event_type`
inferred from two examples):
`event_type`, `correlation_id`, `timestamp`, `conversation_id`, `is_inmail`,
`external_reference`, `campaign {id, name}`, `sender {id}`,
`lead {id, profile_url, full_name, email_address, tags[]}`,
`recent_messages[] {is_reply, message_type, creation_time, message,
voice_note {transcript, transcript_status}}`.
"Webhooks are not signed; `correlation_id` is the only identifier and is assumed to be
stable across redelivery". outbound-sdk keys events on provider + event name +
`correlation_id`, "because two event types can describe one reply". So the first-reply and
every-reply events for one message can arrive as two deliveries, and only a key without the
event type collapses them. A search summary (not opened) says failed deliveries are retried
up to 5 times over 24 h.

**Stopping a lead.** `StopLeadInCampaign` takes `{campaignId, leadMemberId, leadUrl}` and
answers an empty body. `/blacklist/AddLeads` answers `{added, duplicates[],
validationErrors[], entries[] {inputIndex, id, created}}`, which a caller can check per row.
Campaigns created with `CreateV2` default `excludeFromLeadBlacklist` and
`excludeFromCompanyBlacklist` to **true**. `UpdateSettings` cannot change either one later:
its body has only the three "contacted elsewhere" switches and `excludeListId`. Whether a
lead already running in a campaign is stopped by the blacklist is still not stated anywhere.

**Community n8n trigger (Q3).** `@zisenis-digital/n8n-nodes-heyreach`'s HeyReach Trigger:
- registers one HeyReach webhook per selected event (name ≤ 25 chars, `isActive: true`);
  leaving Campaign IDs blank sends `campaignIds: []`, which means every campaign;
- accepts any POST whose `event_type` (upper-cased) is one of the selected events. There is
  no token, header or source check, so anyone who learns the URL can inject "replies";
- on deactivate, calls `DeleteWebhook` and **swallows every error**. HeyReach refuses to
  delete an active hook (R5 2026-11-30). If that holds, the hooks stay registered and keep
  firing at a dead URL while n8n shows a clean deactivation;
- `checkExists` only checks that the id still exists, not `isActive`, so a hook HeyReach
  paused is never noticed.
HeyReach's own `n8n-nodes-heyreach` 1.0.5 is still the latest version and has no trigger.

## Apply
- **Sender watchdog in n8n:** every 15–30 min, call `GET /li_account/GetAccountStatus/{id}`
  per sender, alert on anything but `Connected` with `failureReason`, and space the calls
  (15 requests per 2 s bursts are refused). Log `authIsValid` / `isActive` from
  `GetAll` too: there is no logged-out webhook.
- **HeyReach webhooks into n8n:** use a plain Webhook node with a long random path (custom
  headers may not be settable over the API) instead of the community trigger. Dedupe on
  `lead.profile_url` + last `recent_messages[].creation_time` + message text, not on
  `event_type`. Subscribe to `VOICE_NOTE_RECEIVED` if senders use voice steps: the
  transcript arrives in `voice_note.transcript`.
- **Before deleting a hook,** set `isActive: false` with `UpdateWebhook`, then delete,
  then re-list `GetAllWebhooks` and check it is gone. Do the same audit after deactivating
  any n8n flow that used the community trigger.
- **Blacklist pushes:** read `duplicates` and `validationErrors` from each `AddLeads` call
  and write them back to the suppression sheet. Create campaigns over the API (`CreateV2`,
  blacklist exclusion on by default) or check the switch in the UI, because the API cannot
  turn it on later.

## Lab impact
- 07 reply routing: `HEYREACH_EVENTS` lacks `VOICE_NOTE_RECEIVED` (today an unknown-event
  alert). Map it as a reply whose body is `voice_note.transcript`, or needs_body when the
  transcript is missing / pending. The n8n Set-node mapping into the envelope can follow the
  skeleton above (`lead.profile_url`, last `recent_messages[]` with `is_reply` true). The
  intake comment that a custom header can be configured on the webhook gets a caveat: the
  Corsair schema has no header field on create / update, so the path token stays primary.
- 09 watchdog: HeyReach sender status input (`Connected` / `Disconnected` /
  other = unknown, `failureReason`) and a 15 / 2 s burst window in the HeyReach
  `RateBudget` next to 300 / min.
- 06: `StopLeadInCampaign` needs `campaignId` + `leadMemberId` + `leadUrl` in this schema
  (the 2026-11-30 wrappers said either id). Send both.

## Sources
- https://registry.npmjs.org/@corsair-dev/heyreach/-/heyreach-0.1.0.tgz (README.md, dist/index.js operation catalogue + schemas). Opened 2026-12-12.
- https://registry.npmjs.org/outbound-sdk/-/outbound-sdk-0.25.0.tgz (dist/chunks HeyReach `caveats`, `limits`, `EVENT_TYPES`, `toEvent`). Opened 2026-12-12.
- https://registry.npmjs.org/@zisenis-digital/n8n-nodes-heyreach/-/n8n-nodes-heyreach-1.2.7.tgz (dist/nodes/HeyReachTrigger/HeyReachTrigger.node.js). Opened 2026-12-12.
- https://registry.npmjs.org/-/v1/search?text=heyreach&size=40 (package list, versions, publish dates). Opened 2026-12-12.
- https://outboundsync.com/docs/integrations/engagement/heyreach/webhooks/heyreach-webhook-guide/ (search summary, not opened: ENOTFOUND). "Retried up to five times over 24 hours".
- https://www.heyreach.io/blog/handle-heyreach-replies-with-n8n (search summary, not opened: ENOTFOUND). Payload holds the latest message only; fetch the thread with GetChatroom.
- Not reachable 2026-12-12: docs.heyreach.io, www.heyreach.io, app.unpkg.com, outboundsync.com, www.linkedin.com, expandi.io, help.expandi.io, aimfox.com, developer.unipile.com.
