# R7 · LinkedIn and call funnel per lead, and attributing a meeting to one touch (2026-12-04)

## Question
Project 10 builds the email funnel from raw per-lead events. Can the same be done for
LinkedIn (HeyReach) and calls, i.e. what does each tool expose **per lead** (send, accept,
reply, positive, meeting) and how are its aggregates dated? And when one person got an
email, a LinkedIn message and a call before booking, which touch gets the meeting? Answers
the R7 open question "Funnel for LinkedIn and calls … and how a cross-channel meeting is
attributed to one touch" for HeyReach plus the call side already read in R6. Unipile is
covered only by pointing at the R5 note.

## Findings
Method: `docs.heyreach.io`, `help.heyreach.io`, `posthog.com`, `deepline.com` and
`documenter.getpostman.com` did not resolve from this run (`ENOTFOUND` / proxy 403). I read,
without running them, packages on registry.npmjs.org:
- `outbound-sdk` 0.24.0 (published 2026-12-02, repo `orchidautomation/outbound-sdk`, MIT) —
  a read-only TypeScript SDK over Instantly, Smartlead, HeyReach and EmailBison. Its HeyReach
  adapter ships a `caveats` list that says it was **checked read-only against one live
  HeyReach workspace on 2026-11-14** (more checks 2026-11-16 / 11-17). That is the authors'
  claim; I did not run it. Third party, not HeyReach.
- `@keystrokehq/heyreach` 0.1.6 (zod schema for `GetOverallStats`, third party),
  `n8n-nodes-heyreach` 1.0.5 (vendor node, request shape only), `heyreach-mcp-server` 2.0.5,
  `@slates-integrations/heyreach` 0.3.0 (spec lists the endpoints; stats output typed `any`).

**HeyReach aggregates are event-dated, keyed by UTC day, and one field must not be summed.**
- `POST /stats/GetOverallStats` takes `accountIds`, `campaignIds` (`[]` = all), optional
  `startDate` / `endDate`; `POST /stats/GetOverallStatsByCampaign` returns one row per
  campaign (in `overallStats` and inside each day). No step-level analytics exist
  (outbound-sdk throws `Unsupported` for step scope).
- Fields (keystroke schema + outbound-sdk mapping): `connectionsSent`,
  `connectionsAccepted`, `connectionAcceptanceRate` (percentage), `messagesSent`,
  `totalMessageReplies`, `messageReplyRate` (percentage), `inmailMessagesSent`,
  `totalInmailReplies`, `inMailReplyRate`, `profileViews`, `postLikes`, `follows`,
  `totalMessageStarted`, `totalInmailStarted`. The live API also returns
  `uniqueLeadsContacted` and `autoTaggedInterested`, which the API reference does not list
  (outbound-sdk caveat). Day rows use different names: `connectionRequestsSent`,
  `connectionRequestsAccepted`, `replies`, `messagesReceived`, `conversationsStarted`.
- Shape conflict: the keystroke zod schema types `byDayStats` as an **array** of
  `{date, …}`; outbound-sdk (live-checked) and a Cotera doc (search summary) read it as an
  **object keyed by ISO timestamp** (`"2024-12-17T00:00:00Z"`). A parser should accept both.
- `uniqueLeadsContacted` is **0 on every day** and only counted over the whole range — the
  SDK's 2026-11-16 stress test saw 0 on each of three days and 35 for the three together.
  Adding daily rows gives 0 contacted leads.
- Days are keyed by UTC midnight; the docs say neither which timezone buckets a day nor
  whether `endDate` is inclusive. Nothing indicates a sent-time (cohort) variant like
  Smartlead's `…-by-sent-time`: "acceptances this week / invites this week" mixes cohorts the
  same way Instantly's event-dated email stats do (R7 2026-11-19). outbound-sdk's 0.24.0
  changelog shows the consequence: windowed reply rates could exceed 100 % and it now
  returns `null` instead of a p-value when "a sample has more successes than trials".

**Per lead, HeyReach gives states, not dated events.**
- A campaign lead carries `leadCampaignStatus`, `leadConnectionStatus`,
  `leadMessageStatus` (`MessageReply` = replied) and `lastActionTime`, but **no per-lead
  open / reply counts and no timestamp per step** (caveat: "No lead shape carries open,
  click or reply counts"). `Failed` has no equivalent; `PendingOrExcludedToBeCalculated` is
  not decided yet. The campaign lead list was seen live to include finished leads, although
  the docs say pending only.
- "Positive" is the lead's **auto-tag** (`Interested` / `Not interested` / `Generic` seen
  live), made from the lead's first campaign reply and stored on the lead with no link to a
  message. It is present on saved-list rows and absent from campaign leads and lookups.
- The only dated reply events are messages: `GetConversationsV3` (cursor) returns whole
  threads with `sender` ME / CORRESPONDENT. It lists the sender's **whole LinkedIn inbox**
  (personal messages, recruiters, inbound pitches); the documented `campaignId` on a
  conversation was **empty in every conversation seen live** (2026-11-17) — only the
  `campaignIds` request filter tells which campaign a conversation belongs to, so a
  cross-campaign pull costs a request per campaign.
- Identity: a lead's id is its LinkedIn profile URL; HeyReach matches it regardless of
  scheme / `www` / trailing slash / query but **case-sensitively** (an upper-case slug was
  not found live). No read returns a profile for an email address; the lead email falls
  back `emailAddress` → `enrichedEmailAddress` → `customEmailAddress` with no stated order.
- Webhooks: only the `voice_note_received` payload is documented; payloads are unsigned and
  `correlation_id` is the only identifier (assumed stable on redelivery). Event list as in
  R5 2026-10-26 (`CONNECTION_REQUEST_ACCEPTED`, `MESSAGE_REPLY_RECEIVED`,
  `EVERY_MESSAGE_REPLY_RECEIVED` …), with no meeting event.
- So a LinkedIn funnel per lead has to be built from webhooks (dated, unsigned) or from
  conversation message times, with `leadConnectionStatus` / `leadMessageStatus` only as a
  reconciliation check — never from `GetOverallStats` divided by itself.

**Meetings are not a LinkedIn or dialer fact.** HeyReach records no meeting status on a
lead (outbound-sdk: "Whether a meeting was booked: HeyReach records no meeting status on a
lead", and `meetingsBooked` stays `null` because "opportunities and positive replies are not
meetings"). Aircall gives per-call facts (`call.ended`, tags as dispositions, R6 2026-12-03)
but no meeting object either. The meeting has to come from the CRM / calendar, as project 10
already does for email.

**Cross-channel identity is a link, not a merge.** outbound-sdk's `identity` plugin links a
person across tools only by exact identifiers (normalised email, LinkedIn URL), returns one
record per tool / campaign ("Linked, not merged"), and `found: false` means "the link is
unknown, not absent". Its `person_summary` keeps a per-channel row (`email` | `linkedin`)
with `firstContactedAt`, `lastContactedAt`, `lastRepliedAt`, and counts auto-replies apart.

**Attribution models** (search summary, not opened: HubSpot glossary / Cometly posts):
last-touch credits the final interaction and hides the earlier sequence; practitioners
suggest position-based for outbound. None of the opened packages attributes a meeting to a
channel; that rule is the lab's to define.

## Apply
- In a HeyReach report (n8n or Clay), read `uniqueLeadsContacted` over the **whole range**
  in one call — never sum the daily rows (they are 0). Treat `connectionAcceptanceRate` /
  `messageReplyRate` as percentages of event-dated counts, not cohort rates; for "accept
  rate of last week's invites", store `CONNECTION_REQUEST_SENT` / `…_ACCEPTED` webhook
  events per profile URL and compute it on the invite cohort.
- Store LinkedIn URLs lower-cased **and** as HeyReach returned them; look leads up with the
  stored form — HeyReach's match is case-sensitive.
- Don't count a HeyReach `Interested` auto-tag as a meeting or as a message-level reply
  class; it is the lead's newest tag from the first reply. Meetings come from the CRM /
  calendar only.
- For "which channel booked it", keep a per-person touch log (email send, LinkedIn message,
  call with `call.ended`) keyed by email **and** LinkedIn URL, and report the meeting both
  as last-touch channel and as "channels touched before the meeting" — the two together
  stop a call that happened after an email reply from taking all the credit.

## Lab impact
- Project 10: add a cross-channel extension — person key = email or LinkedIn URL linked by
  exact identifiers (no fuzzy merge; unlinked = unknown, reported), LinkedIn kinds
  (`connection_sent`, `connection_accepted`, `li_reply`) and call kinds (`call_connected`)
  from dated events only; a CRM meeting attributed to the last touch within a lookback
  window **plus** the list of channels touched, and a reconciliation check against HeyReach
  `GetOverallStats` that never sums `uniqueLeadsContacted` across days. New ROADMAP 10 item.
- Project 06 / 09: HeyReach webhooks are unsigned — keep the shared-secret `customHeaders`
  rule from R5 2026-11-30; dedupe on `correlation_id`.

## Sources
- https://registry.npmjs.org/outbound-sdk/-/outbound-sdk-0.24.0.tgz — opened 2026-12-04 (README, CHANGELOG 0.24.0, `dist/heyreach/index.js` stats mapping, HeyReach `caveats` in `dist/chunks/chunk-AS7E3SIW.js`, `dist/identity/plugin.d.ts`, `dist/insights/people/person-summary.d.ts`, `dist/insights/ops/channel-mix.d.ts`)
- https://registry.npmjs.org/@keystrokehq/heyreach/-/heyreach-0.1.6.tgz — opened 2026-12-04 (`dist/actions/get-overall-stats.mjs` zod schema)
- https://registry.npmjs.org/n8n-nodes-heyreach/-/n8n-nodes-heyreach-1.0.5.tgz — opened 2026-12-04 (`StatsOperations.js` request body)
- https://registry.npmjs.org/heyreach-mcp-server/-/heyreach-mcp-server-2.0.5.tgz — opened 2026-12-04 (`dist/heyreach-client.js`: no per-campaign analytics endpoint)
- https://registry.npmjs.org/@slates-integrations/heyreach/-/heyreach-0.3.0.tgz — opened 2026-12-04 (`docs/SPEC.md`, stats output typed `any`)
- https://cotera.co/docs/reference/tools/individual-tools/hey-reach — search summary, not opened (`byDayStats` keyed by ISO date strings)
- https://www.hubspot.com/glossary/last-touch-attribution, https://www.cometly.com/post/multi-touch-outbound-attribution — search summary, not opened
- docs.heyreach.io, help.heyreach.io, posthog.com, deepline.com, documenter.getpostman.com — ENOTFOUND 2026-12-04, not used
