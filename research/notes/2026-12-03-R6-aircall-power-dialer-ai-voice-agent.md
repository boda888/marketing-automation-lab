# R6 · Aircall: click-to-call, Power Dialer queue, AI Voice Agent calls and call-state webhooks (2026-12-03)

## Question
Open R6 questions: what does Aircall's API give a "call when engaged" flow — how does an
automation put an engaged lead in front of a rep (click-to-call or a dialer queue), how does
it learn the call's outcome (call-state webhooks, dispositions), and how is that synced back
to the sequence? Second: Aircall now has outbound AI Voice Agents — how are those calls
created, are they idempotent, and how is their outcome reported?

## Findings
Method: developer.aircall.io, ecfr.gov, docs.fcc.gov, Retell / ElevenLabs / Kixie hosts did
not resolve from this run (DNS, same block as earlier R6 runs). I read, without running
them, packages from registry.npmjs.org and pypi.org: Aircall's own browser SDK
`aircall-everywhere` 2.0.6 (2026-05-26, published by `aircall-ci`), the third-party Python
client `aircall-api` 2.1.0 (2026-09-07, MIT, says it covers "all 94 endpoints" of the API
reference), Pipedream's `@pipedream/aircall` 0.5.1 (2026-09-08), an Activepieces-style
connector `@agnocon/piece-aircall` 0.1.7 (2026-09-01), the community n8n node
`n8n-nodes-aircall-community` 0.1.2 (2026-03-21) and `@cognidesk/integration-contact-center-aircall`
0.0.6 (2026-07-02). Nothing was called live; facts below are only as good as those packages.
No Kixie package exists on npm (search 2026-12-03, 0 results).

**There is no official server-side Aircall SDK.** Cognidesk's package records the same
check ("no-suitable-server-side-public-api-sdk", checked 2026-06-25): `aircall-everywhere` is
a browser iframe SDK. Every server integration is plain REST on `https://api.aircall.io/v1`
with Basic auth (API ID + token) or an OAuth bearer token; `GET /v1/ping` checks credentials.

| Need | What the packages show |
|---|---|
| Click-to-call from a CRM / web page | `aircall-everywhere` embeds `workspace.aircall.io` and `send('dial_number', {phone_number})`; fails with `in_call` while the rep is on a call (retry after). It emits `outgoing_call {from, to, call_id}`, `outgoing_answered {call_id}`, `call_ended`, `comment_saved`, `external_dial` and `powerdialer_updated` (no payload) to the page — so the page knows the Aircall `call_id` for the lead it dialled |
| Server-side "start a call for rep X" | `POST /v1/users/{user_id}/calls` with `to` (+ number), and `POST /v1/users/{user_id}/dial` (docstrings only, no body documented in the client) |
| Power Dialer queue | one `dialer_campaign` **per user**: `GET / POST / DELETE /v1/users/{id}/dialer_campaign`; `POST …/dialer_campaign/phone_numbers {phone_numbers: [...]}` adds numbers; `GET …/phone_numbers` returns them under `numbers` (the client notes that reading `phone_numbers` silently gave an empty list) with `id`, `number`, `called` (bool), `created_at`; `DELETE …/phone_numbers/{id}` removes one. **Entries carry only a phone number** — no lead id, no metadata |
| Call object | `id` (Int64), `sid` / `call_uuid`, `direct_link`, `started_at` / `answered_at` (null if not answered) / `ended_at` (Unix), `duration` (includes ringing), `status` `initial / answered / done`, `direction`, `raw_digits` (E.164 or `anonymous`), `missed_call_reason` (6 values, mostly inbound: `out_of_opening_hours`, `short_abandoned`, `abandoned_in_ivr`, `abandoned_in_classic`, `no_available_agent`, `agents_did_not_answer`), `cost` (deprecated, US cents), `user`, `contact`, `comments[]`, `tags[]`, `recording` (MP3 URL valid 1 h) / `recording_short_url` (3 h), `voicemail`, `ai_voice_agents[]` (with `fetch_aiva_conv`) |
| Disposition back from the rep | **tags** (`POST /v1/calls/{id}/tags {tags: [ids]}`; event `call.tagged`) and **comments** (`POST /v1/calls/{id}/comments {content}`; event `call.commented`). No disposition enum: the outcome vocabulary is whatever tags the account defines. The Agnocon connector describes tagging as replacing the call's tag set (idempotent) and commenting as append-only (a retry duplicates the note) — connector text, not vendor docs |
| Push context into the rep's screen | `POST /v1/calls/{id}/insight_cards {cards: [...]}` during a call |
| Search / pull | `GET /v1/calls` (`from`, `to`, `order`, `page`, `per_page` 1–50), `GET /v1/calls/search` (`direction`, `phone_number`, `tags[]`, `fetch_contact`), transcription, summary, sentiments, topics, action items |
| Webhooks | `POST /v1/webhooks {url, events[], custom_name}` → `webhook_id` (UUID) and a **`token`**; `PUT` can update `url`, `events`, `active`. Body is `{event, data, …}`. Events seen in the packages: `call.ended`, `call.tagged`, `call.commented`, `message.received`, `number.created`, plus `call.created / answered / hungup / archived / assigned / external_transferred` named in the client's field comments, and `ai_voice_agent.started / ended / escalated / summary`. **Neither Pipedream nor the Agnocon connector checks the token** — any POST to the URL is accepted. Pipedream dedupes `call.ended` on `id + ended_at` and `call.tagged` on `id + tag ids` |
| Rate limit | 429 with `Retry-After`; the Python client raises `RateLimitError(retry_after)` and **does not retry**. The numeric limit was not in any package (vendor docs blocked) |

**AI Voice Agent outbound calls** (from the Python client, the only package that has them):
- `POST /v1/outbound-calls/agents/{agent_id}` with `contact_phone` (E.164), **`idempotency_key`
  (required; reuse → 409)**, `context` (values for every `{{variable}}` in the agent's first
  message and voicemail — a missing one gets the call rejected; an ISO-8601 UTC datetime in
  context needs a `timezone` key too) and `expiration_seconds` (60–86,400, default 3,600).
- The answer is **202, queued**: `{id, idempotency_key, status: PENDING, virtual_agent_id}`,
  then `INITIATED → IN_PROGRESS → COMPLETED | FAILED`. Concurrency: 5 agent calls per company,
  1 per agent number; a call not started before `expiration_seconds` is dropped.
- The agent and its number are configured in the Aircall dashboard; the API only triggers.
- Outcome: webhook `ai_voice_agent.ended` with `call_end_reason` ∈ `answered`, `escalated`,
  `disconnected`, `caller_hung_up`; `ai_voice_agent.escalated` with `escalation_reason`;
  `ai_voice_agent.summary` with `extracted_data` (answers to intake questions). The call
  object's `ai_voice_agents[].end_reason` is a free string and escalation targets are
  `branch / user / team / external`.
- No DNC / consent field on the request, and no cost field on the agent objects.

Compared with the voice vendors in earlier R6 notes, Aircall is the only one besides Retell
with an idempotency key on AI call creation — and here it is required — and the only one whose create call
is explicitly asynchronous (202 + status), so "no call id yet" is a normal state, not an error.

Compliance (FCC 24-17 / 47 CFR 64.1200) is still not opened: ecfr.gov and docs.fcc.gov DNS
blocked again on 2026-12-03.

## Apply
- "Call when engaged" with Aircall in n8n: on a reply / repeat-open / pricing-page visit,
  `POST /v1/users/{rep_id}/dialer_campaign/phone_numbers` for the owning rep — but first
  `GET …/phone_numbers` and skip numbers already queued, and keep your own table
  `phone → lead id, campaign, queued_at`, because the queue entry carries nothing but the
  number. Remove the entry (`DELETE …/phone_numbers/{id}`) when the lead replies "stop" or
  books, so the rep does not call a lead that already converted.
- Give reps a short fixed set of Aircall tags as dispositions (Connected – meeting,
  Connected – not now, Voicemail, No answer, Wrong number, Do not call) and subscribe one
  webhook to `call.ended` + `call.tagged`. Route by tag name in n8n: Do not call → sequencer
  unsubscribe + CRM DNC; meeting → stop sequence; voicemail / no answer → let the sequence
  continue. `call.ended` alone has no outcome for outbound calls (status is just `done`).
- In the n8n Webhook node, compare the body's `token` with the one returned when you created
  the hook (n8n IF / Code, constant-time) and drop mismatches — the Pipedream / Activepieces
  style connectors skip this. Dedupe on `call id + event + ended_at` (or tag ids).
- Aircall AI Voice Agent from n8n: idempotency key = `lead_id:call_task_id`, never
  `$execution.id`; treat 409 as "already queued", not an error; set `expiration_seconds` to
  your calling window (e.g. 1,800) so a call queued behind the 5-call cap is not placed at 7 pm;
  run your DNC / consent filter before the HTTP node — Aircall has no field for it.
- Recording URLs expire in 1–3 hours: copy the MP3 or the transcript to your storage in the
  `call.ended` handler, don't store the link in the CRM.

## Lab impact
14 (calls): the adapter interface must allow an **async create** (202 + provider request id,
status PENDING → … → FAILED / COMPLETED, expiry) next to the synchronous ones, and a
**human-dialer** adapter whose "create" is "add to rep X's queue" with a local
`phone → lead` map, dedupe against the queue, and removal on stop / meeting. Outcome mapping
must accept account-defined tags (configurable map, unmapped → `needs_review`) and Aircall
AI `call_end_reason`. Webhook intake: Aircall `token` compare + dedupe on call id + event +
`ended_at`. Edited ROADMAP 14 items; no code this run.

## Sources
- https://registry.npmjs.org/aircall-everywhere (2.0.6, tarball README read) — opened 2026-12-03
- https://pypi.org/pypi/aircall-api/json → `aircall_api-2.1.0-py3-none-any.whl` (resources/dialer_campaign.py, ai_voice_agent.py, webhook.py, user.py, call.py; models/call.py, ai_voice_agent.py, dialer_campaign.py, webhook.py; client.py) — opened 2026-12-03
- https://registry.npmjs.org/@pipedream/aircall (0.5.1, app + webhook sources) — opened 2026-12-03
- https://registry.npmjs.org/@agnocon/piece-aircall (0.1.7, auth, client, call-ended trigger, tag / comment / find-calls actions) — opened 2026-12-03
- https://registry.npmjs.org/n8n-nodes-aircall-community (0.1.2, call resource: get / getAll / search only) — opened 2026-12-03
- https://registry.npmjs.org/@cognidesk/integration-contact-center-aircall (0.0.6, SDK decision + transfer adapter) — opened 2026-12-03
- https://registry.npmjs.org/-/v1/search?text=kixie (0 results) — opened 2026-12-03
- developer.aircall.io, www.ecfr.gov, docs.fcc.gov, www.retellai.com, docs.retellai.com, elevenlabs.io, www.kixie.com: DNS-blocked 2026-12-03, not opened
