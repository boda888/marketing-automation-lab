# 14 · Calls & AI voice

**The pain:** engaged leads never get a call, or the whole sequence stalls waiting for one.
A "call" step inside the sequence blocks every lead behind it when reps cannot keep up; a
call list kept beside it in a sheet drifts — leads who booked or unsubscribed still get
rung, the same number sits in a rep's dialer twice, and when the call ends nobody can tell
which lead it was, because the dialer queue holds only a phone number.

Status: **0.0.26** (2026-12-28) — call-task engine, dialer-queue sync plan, a SQLite store
for both, a FastAPI service over the store, an Aircall tag -> outcome intake, an Aircall
Power Dialer client that runs the whole queue sync (read -> plan -> apply -> commit), a
stdlib HTTP transport for it, a `calls-sync-queues` CLI and an authenticated
`POST /v1/calls/queue/sync` route that run one tick under a per-database tick lock, and an
n8n schedule workflow ([`n8n/queue-sync-tick.json`](n8n/queue-sync-tick.json)) for it;
tests against a fake Aircall in memory and over real HTTP on 127.0.0.1; and an AI
voice-agent dispatch interface (gates before create, the lab's own idempotency key, async
create states) with a fake provider and an Aircall AI Voice Agent provider, its attempt
ledger persisted in the store with a claim committed before every create request, and an
authenticated `POST /v1/calls/voice/dispatch` tick over the voice rep's tasks, plus routes
for a person to read the ledger and resolve an `outcome_unknown` attempt without SQL; and
leased e-mail holds stored with the task change, their vendor requests in an outbox that
the API opens, ends and hands to a relay — an n8n schedule
([`n8n/hold-relay-tick.json`](n8n/hold-relay-tick.json)) that sends them through the
sequencer's API and reports the vendor's status code back, with reconcile schedules
([`n8n/hold-reconcile-smartlead.json`](n8n/hold-reconcile-smartlead.json),
[`n8n/hold-reconcile-lemlist.json`](n8n/hold-reconcile-lemlist.json)) that check those
holds against each sequencer's paused leads.

## What exists

```
engagement events (reply class from 07, opens / clicks, site visits, stops)
   --TaskEngine.ingest--> one open CallTask per lead: CALL -> Callback -> Done / Cancelled
                          (sequence keeps running; rep outcome -> stop / continue hint)
open tasks + live rep queues + PhoneMap
   --plan_queue_sync--> add numbers per rep, remove entries (with reason), map rows,
                        conflicts / foreign / awaiting-outcome reports
```

### Call tasks (`calls.tasks`)

- **Triggers** (`TriggerRules`): a reply classified `interested` or `question` (project 07
  vocabulary); `min_opens` (3) opens or `min_clicks` (2) clicks of distinct events within
  `window_hours` (72); a visit to a high-intent path (`/pricing`, `/demo`, `/contact`).
  An out-of-office reply or a single open is not a trigger.
- **Never in front of the sequence.** Creating a task does nothing to the sequence. Only
  facts that would also stop e-mail — `unsubscribe`, `bounce_hard`, `meeting_booked`,
  `do_not_call`, a reply classified `not_interested` / `unsubscribe` / `wrong_person` —
  cancel the open task and stop the lead from getting new ones.
- **One open task per lead** across campaigns; further triggers are appended as evidence.
  Every task lists the events behind it (`source`, `event_id`, `kind`); the task id is a
  hash of the lead and the opening event, so a replay gives the same id.
- **Skipped, with a reason**, never silently: `no_usable_phone` (placeholder, or no country
  code — `normalise_phone` returns E.164 or `None` and never guesses a country),
  `no_owner_rep`, `do_not_call`. Redelivered events (same `source` + `event_id`) change
  nothing.
- **States:** `call` → `callback` (rep sets `callback_at`; capped by `max_attempts`, after
  which the task closes as `max_attempts`) → `call` again via `release_due(as_of)` → `done`
  with an outcome, or `cancelled`. Illegal moves raise `TransitionError`.
- **Outcomes** are a closed set (`connected`, `meeting`, `not_interested`, `do_not_call`,
  `wrong_number`, `no_answer`, `voicemail`, `max_attempts`); vendor dispositions must be
  mapped first. `complete()` returns the sequence hint: `stop` for meeting /
  not interested / do-not-call (which also stop the lead), else `continue`.
- **Cooldown:** after a task closes, a new one opens only after `cooldown_days` (14) — except
  for a reply.

### Dialer-queue sync (`calls.queue`)

Shaped on Aircall's Power Dialer (one queue per user; entries `id`, `number`, `called`,
`created_at`; add by number list, delete by entry id — read from the `aircall-api` 2.1.0
client, research note [R6 2026-12-03](../../research/notes/2026-12-03-R6-aircall-power-dialer-ai-voice-agent.md)).

- `plan_queue_sync(tasks, queues, phone_map, as_of)` is a pure diff against the queues **as
  they are now**, so a lost add is planned again next run and a successful one is not
  repeated.
- A `call` task's number sits in its owner's queue exactly once; pending callbacks and
  closed tasks are removed (`callback_pending`, `task_closed`); a reassigned task moves
  (`reassigned`); duplicate entries are trimmed to the oldest (`duplicate_entry`).
- One number on open tasks of two different leads (a shared switchboard) is queued for
  neither and reported in `conflicts`; an existing lab entry for it is removed
  (`shared_phone`).
- An entry the dialer already `called` stays and is not re-added (`awaiting_outcome`) — the
  disposition is pending.
- `foreign`: entries the lab never mapped (hand-added by a rep, or unparsable) are reported,
  never deleted. A hand-added entry that matches the rep's own open task is adopted.
- `PhoneMap.apply(plan)` writes the map rows — call it after the vendor calls succeeded.
  Rows are never deleted by the sync, so a late disposition for a closed task still joins
  back to its lead with `lookup_number(raw_digits)`.

### Calling hours (`calls.hours`)

A Power Dialer rings whatever is in the queue when the rep presses start, in the rep's
time zone, not the lead's. With a window set (`CallingHours`, default Mon–Fri 09:00–18:00,
`end` exclusive; CLI / API: `CALLS_CALLING_HOURS="mon-fri 09:00-18:00"`), each tick queues a
number only while it is inside the window **in the lead's local time**; unset = no gate.

- **Lead zone:** an explicit IANA zone on the lead (`timezone` in `/v1/calls/events`, e.g.
  from enrichment or the CRM; a later event can supply it) wins; otherwise the phone's
  country code, but only for the 48 countries whose numbers all share one UTC offset
  (derived from libphonenumber's prefix -> zone data, `phonenumbers` 9.0.45, read
  2026-12-11). +1, +7, +52, +55, +61, +62, +64, +34 (Canaries), +351 (Azores) span several
  offsets and are never guessed. A misspelt explicit zone is not replaced by the phone's.
- **Held, with a reason:** a task outside the window (`outside_calling_hours`) or without
  a knowable zone (`timezone_unknown`) is not added and is listed in the plan's / report's
  `held` (task id -> reason; `counts.held`); a lab entry of it is removed with that reason
  and the next tick inside the window adds it again. The phone-map row stays, so a late
  tag still joins back. A hand-added entry stays `foreign`.
- Which hours are lawful where is the operator's decision; the default is business hours,
  not legal advice. Do-not-call stays the task engine's stop (`do_not_call`).

### AI voice-agent dispatch (`calls.voice`)

A human dialer only queues a number; an AI voice agent places the call itself, so every
check that would stop a rep runs in code **before** the create request leaves.

```python
d = VoiceDispatcher(
    provider,
    agent_id="agent-1",
    hours=CallingHours(),
    dnc=dnc_numbers,
    stop_reason=engine.stop_reason,
)
decision = d.dispatch(task, now, context={"first_name": "Ada"})
# decision.action: created / held / skipped / in_flight / adopted / rejected /
#                  outcome_unknown / needs_review; d.attempts is the ledger (key -> attempt)
```

- **Gates, in order:** the task is in `call` (a callback or closed task is skipped); the
  lead is not stopped (`TaskEngine.stop_reason`: unsubscribe, meeting, a do-not-call
  outcome); the number is not in `dnc`; the lead's local time is inside the calling window
  (`held`: `outside_calling_hours`, `timezone_unknown`, or `calling_window_closing` when
  under 60 s are left). An unresolved attempt passes the gates again before any re-send.
- **Consent gate** (`calls.consent`, 0.0.24): with `consent_policy=ConsentPolicy(...)` and
  `consent=<lead_id -> ConsentRecord | None>`, no call leaves without a record for this lead
  **and this number** that names its basis (`express_written` / `express` /
  `legitimate_interest`), evidence a person can check (form id, recording ref, LIA doc),
  capture time and source. Fail closed: no record -> `held: consent_missing`; another
  number -> `consent_other_number`; a basis the policy does not accept (default: only
  `express_written`) -> `consent_basis_not_allowed:<basis>`; older than `max_age` ->
  `consent_stale`; captured in the future -> `consent_in_future`; withdrawn -> `skipped:
  consent_withdrawn`. A withdrawal stays on the record, and `merge_consent` refuses an older
  record or one captured before the withdrawal, so a re-imported opt-in cannot revive it.
  Why: the FCC's 2024 ruling (FCC 24-17) treats AI-generated voices as artificial voice
  under the TCPA, so prior express consent is needed, written for marketing calls (law-firm
  summaries via search, ruling text not opened; not legal advice). Which bases count where
  is the operator's policy, not a guessed default.
  Persisted (0.0.25) in the store's `lead_consent` table (`put_consent` / `withdraw_consent`
  / `consent_for`); the dispatch tick reads each lead's record from the store right before
  its create, so a withdrawal that lands mid-tick holds the next call. Routes:
  `PUT /v1/calls/consent/{lead_id}` `{phone, basis, evidence, captured_at, source}` (phone
  normalised to E.164, re-send = `changed: false`, 409 for an older record or one captured
  before a withdrawal), `POST /v1/calls/consent/{lead_id}/withdraw` `{evidence, at?}` (404
  without a record — the lead is held anyway), `GET /v1/calls/consent/{lead_id}`. The
  service built by `app_from_env` always runs the gate: `CALLS_VOICE_CONSENT_BASES` (comma
  list, default `express_written`) and optional `CALLS_VOICE_CONSENT_MAX_AGE_DAYS`; there is
  no switch to turn it off.
- **Own idempotency key** per task attempt (`attempt_key`: same task + attempt number ->
  same key; a callback gets a new one). One key creates at most one call; a later
  dispatch for it returns `in_flight` with its state.
- **Async create is a state:** an accepted create is `queued` (Aircall AI Voice Agent: 202
  `PENDING`, no call yet), then `in_progress` / `completed` / `failed` via
  `record_status(key, provider_status, at)`; final states never move back, unknown status
  words are kept as detail.
- **Expiry = the calling window:** `expires_at` is the earlier of `lifetime` (1 h) and the
  end of today's window in the lead's zone, so a call stuck behind the vendor's concurrency
  cap is dropped by the vendor instead of placed at 19:00 the lead's time.
- **Unknown is never redialled blind.** A timeout / 5xx / 200 without a call id is
  `outcome_unknown`. Next dispatch: a provider with a native key (`native_idempotency`:
  Aircall 409 on reuse, Retell) gets the same key again; otherwise the call is looked up by
  the key first (found -> `adopted`, not found -> re-sent); a provider that can do neither
  leaves the attempt in `needs_review`, never re-sent. A 4xx is `rejected`, not retried.
- `FakeVoiceProvider` scripts answers (`ok`, `reject`, `unknown_sent`, `unknown_lost`) and
  counts calls placed per number, so tests prove "rings once".

**Aircall AI Voice Agent** (`calls.aircall_voice.AircallVoiceProvider`, on the same
`AircallQueueClient` — auth, pacing and retry table shared): `POST
/v1/outbound-calls/agents/{agent_id}` with `contact_phone`, `idempotency_key`, `context`
and `expiration_seconds` = seconds left until `expires_at`, clamped to 60..86,400 (shape
from the `aircall-api` 2.1.0 client, not run against a live account).

- 202 `{id, status: PENDING}` -> `queued` (the `id` is the outbound *request* id, not a
  call id); 409 -> already queued (`duplicate`), so the key is native and a timed-out
  create is safely re-sent with the same key; 5xx / timeout after send / a 202 without `id`
  / a 429 wait over the limit -> `outcome_unknown`; other 4xx and 3xx -> `rejected` with
  the vendor message.
- A `context` value that looks like an ISO datetime without a `timezone` key is rejected
  before anything is sent (Aircall requires the key for datetime values).
- No read-back endpoint for an outbound request exists in the client, so `lookup` raises
  `LookupUnsupported`; `ai_voice_agent.*` webhooks carry `call_id` + the external number,
  so a call joins back through the number (see AI-voice webhooks below).

**Persisted ledger** (`CallStore.dispatch_voice`, 0.0.12): the in-memory `d.attempts` is
lost on a restart, and a restart between "request sent" and "answer stored" is exactly when
a blind redial happens. So the store wraps `dispatch`:

```python
decision = store.dispatch_voice(d, task, now, {"first_name": "Ada"})
store.record_voice_status(decision.attempt.idempotency_key, "COMPLETED", later)
store.voice_attempts("outcome_unknown")  # what a person has to check
```

- the stored attempt for the task's key replaces whatever the dispatcher holds in memory;
- right before each create request the attempt is committed as `outcome_unknown`, `sends`
  counted, with a claim lease (default 2 min, longer than any create timeout) — a
  compare-and-set on the stored `sends`, so of two processes only one sends and the other
  answers `in_flight` / `send claimed elsewhere`;
- the answer is committed in a second transaction (again compare-and-set), claim cleared;
- a crash in between leaves `outcome_unknown`: after the lease the next dispatch re-sends
  only with a native key, looks the call up when it can, and otherwise reports
  `needs_review` — the number is never rung twice (tests crash the process mid-request);
- the claim compares the whole stored row (0.0.14), not only `sends`: a webhook status or a
  person's resolution written after a dispatch read the row (e.g. during its lookup) makes
  that dispatch answer `in_flight` instead of sending over it — before 0.0.14 the claim
  overwrote such a status and the call was created again;
- held / skipped dispatches write no row; final states never move back on a late status.

**Dispatch tick** (`calls.voice_batch.dispatch_due`, `POST /v1/calls/voice/dispatch`,
0.0.13): which tasks an AI agent rings is explicit. A task goes to the agent only when its
owner is the **voice rep** (`CALLS_VOICE_REP`, e.g. `ai-voice`), a pseudo-rep with no
Aircall user id. The queue sync skips that rep on purpose: it does not read it, does not
report it as unread and never queues its tasks. So a lead is in a human rep's Power Dialer
or rung by the agent, never both. Moving a task between the two is
`/v1/calls/tasks/{id}/reassign`; the human queue entry is removed on the next sync tick.
Per tick:

- due callbacks are released (new attempt number -> new key);
- tasks whose attempt already has a provider answer are counted as `waiting` and do not
  use up `limit`, so calls waiting for an outcome cannot starve new ones;
- the rest go oldest first, up to `limit` (default 50, max 500), through
  `CallStore.dispatch_voice`. Each task and its lead's stop state are re-read from the store
  first, so an unsubscribe landing mid-tick stops the next create;
- per-lead agent variables come in the body as `contexts: {lead_id: {...}}`;
- a provider exception stops the tick (the claim already says `outcome_unknown`).

The report has one decision per task, counts by action, `waiting`, `remaining`, `stopped`
and every `outcome_unknown` attempt in the ledger. `ok` is false whenever a person should
look. Env: `CALLS_VOICE_AGENT_ID` + `CALLS_VOICE_REP`, with the queue sync's Aircall
credentials, plus the consent policy (`CALLS_VOICE_CONSENT_BASES`, see the consent gate
above: a lead without an accepted record is `held: consent_missing` on every tick until one
is recorded). A voice rep that also has an Aircall user id is refused at start-up.

```bash
curl -X POST localhost:8000/v1/calls/voice/dispatch -H "Authorization: Bearer $CALLS_API_TOKEN" \
     -H 'Content-Type: application/json' -d '{"limit": 20, "contexts": {"lead-1": {"first_name": "Ada"}}}'
```

n8n: [`n8n/voice-dispatch-tick.json`](n8n/voice-dispatch-tick.json) posts the tick every
10 minutes with `limit` from its Config node. The HTTP node never retries, because a lost
create is resolved by the ledger and not by a re-post. A 200 with `ok: false` sends a
counts-only alert (no lead ids or numbers; the stop reason is reduced to a flag). When
attempts have an unknown outcome, the alert also carries `review`
(`GET <calls_url>/v1/calls/voice/attempts?state=outcome_unknown`) and `resolve`
(`POST .../attempts/{idempotency_key}/resolve`) — links that still need the bearer token,
so the person on call gets from the alert to the answer without SQL (0.0.16). Any
other status goes to Stop and Error. A tick that ran pings 09's watchdog check
`calls-voice-dispatch`. Tested by structure, and the IF rules are fed real route answers;
the workflow was never imported into a running n8n.

**Resolving `outcome_unknown` by hand** (0.0.14): with no native key and no lookup by key,
an unknown attempt stays `needs_review` until a person checks the provider's dashboard.

```bash
curl "localhost:8000/v1/calls/voice/attempts?state=outcome_unknown" -H "Authorization: Bearer $CALLS_API_TOKEN"
curl -X POST localhost:8000/v1/calls/voice/attempts/vc_.../resolve -H "Authorization: Bearer $CALLS_API_TOKEN" \
     -H 'Content-Type: application/json' -d '{"resolution": "not_placed", "note": "ops: no call in the dashboard"}'
```

- `GET /v1/calls/voice/attempts?state=&limit=` lists the ledger (`count` = total) with
  `claimed: true` while a dispatch is sending that attempt right now;
- `not_placed`: no call exists. The attempt stays `outcome_unknown`, marked
  `confirmed_absent`, and the next tick re-sends it through every gate (task still CALL,
  lead not stopped, DNC, calling hours) without a lookup. One send uses up the
  confirmation, so a second timeout needs a person again;
- `adopt`: the call exists — `call_id` required, state from `provider_status` (default
  `queued`; `COMPLETED` / `FAILED` etc. map as for webhooks), and the tick stops redialling;
- `note` (who checked, what they saw) is required and kept in `detail`. 404 unknown key,
  409 when the attempt already has an answer or a send is claimed (the server's clock
  decides, not the caller's), 422 for a resolution that makes no sense.

**AI-voice webhooks** (`calls.voice_intake`, 0.0.15–0.0.16): subscribe the same Aircall webhook
to `ai_voice_agent.started` + `.ended` + `.escalated` + `.summary`; they reach
`POST /v1/calls/aircall/webhook` with the same body `token` check as dispositions.

- Join: an attempt already holding the event's `call_id`, else the **one** open attempt
  (queued / in_progress / outcome_unknown, no call id yet) for `external_caller_number`
  whose lifetime covers the call's `started_at` (±5 min). None -> `unmatched`; two or more
  -> `needs_review`, never a guess. Another agent's call (e.g. an inbound agent) ->
  `ignored`. `escalated` / `summary` carry no number in the model, so they join by
  `call_id` only. One arriving before `started` / `ended` gave the attempt its call id is
  parked (`deferred`, 200 to Aircall) while an open attempt still waits for a call id, and
  applied as soon as `started` / `ended` match (the route's result lists it under
  `replayed`) or by any later replay; after an hour (`AWAIT_CALL_ID`) it is `unmatched`
  (0.0.23). Every event carries `ai_voice_agent_session_id` too (aircall-api 2.1.0
  model), but the outbound request's answer gives neither id, so it cannot join earlier.
- `started` -> attempt `in_progress` with `call_id`; it also adopts an `outcome_unknown`
  attempt (the webhook proves the call exists). `ended` -> attempt `completed` with
  `end_reason`, and the task outcome from `CALLS_VOICE_END_REASON_MAP` (JSON
  `call_end_reason` -> an outcome or `callback`, e.g. `{"answered": "connected",
  "disconnected": "callback"}`; callbacks wait `CALLS_CALLBACK_AFTER_HOURS`). No map, an
  unmapped or a missing reason -> `needs_review`: the task stays open for a person and the
  tick does not redial it (its attempt is completed). No default map ships, because what
  `answered` means for an outbound agent call is not documented in anything the lab read.
- Deduped on `call_id + event` (redelivery -> stored result + `duplicate: true`); final
  states never move back (`started` after `ended` -> `stale`); a task closed meanwhile ->
  `late`; a task reassigned off the voice rep -> `needs_review`.
- An event for an attempt whose send is claimed right now -> **200 `deferred`** (0.0.19):
  the event is parked in `deferred_voice_events` and nothing else is written, so the
  dispatch's answer is not overwritten. The voice dispatch route replays parked events
  after each tick (`deferred_replay` counts in its report) and
  `POST /v1/calls/aircall/deferred/replay` does it on demand; an Aircall redelivery that
  arrives first is applied normally and drops the parked copy. Until 0.0.18 this was a 409,
  but Aircall counts every non-2xx (and every answer slower than 5 s) and disables the
  webhook after 50 failures, retrying failed events for 12 h (open-source integrations
  quoting the Aircall reference, R6 2026-12-22 — not developer.aircall.io itself).

- `summary` (0.0.16): `extracted_data` (answers to the agent's intake questions) through
  `CALLS_VOICE_SUMMARY_MAP` (JSON `{field: {answer: outcome}}`, outcomes only `meeting` /
  `not_interested` / `do_not_call`, e.g. `{"book_meeting": {"yes": "meeting"},
  "do_not_call": {"true": "do_not_call"}}`; names and answers case-insensitive, booleans as
  `true` / `false`). `do_not_call` anywhere wins and also closes a task reassigned to a
  person; `meeting` / `not_interested` close the task only while it is open on the voice
  rep (two different ones -> `needs_review`). Heard after the end reason closed the task
  with a weaker outcome (`connected`) -> `stopped`: the lead is stopped (no new task ever)
  and the sequence hint is `stop`, the closed task's outcome is kept. No map / no mapped
  answer -> `recorded`. Only answer **keys** are echoed (`answer_keys`): values can be a
  name or an e-mail.
- `escalated` (0.0.16): `escalation_reason` (trimmed, <= 200 chars) is kept on the attempt
  and listed by `GET /v1/calls/voice/attempts`; the task is untouched — the person who
  took the call tags it and `call.tagged` decides.

Payload fields come from the `aircall-api` 2.1.0 `AIVoiceAgent` model (read 2026-12-15 and
2026-12-16: `extracted_data: dict | None`, summary only; `escalation_reason: str | None`,
escalated only). Aircall's Zapier help article (seen only as a search summary) shows the
answers as a list ("Data Extracted Data Answer"), so a live payload may nest them: a
non-object `extracted_data` is `rejected`, never guessed at;
the joining assumption that the webhook's `ai_voice_agent_id` equals the `{agent_id}` used
to create the call is unconfirmed. Never run against a live delivery.

Not yet: a summary or escalation that arrives before the call id is known is not held
for a later join; Retell / Vapi / ElevenLabs / Bland providers. The dispatch tick was never run against a
live Aircall account.

### Leased hold on the e-mail step (`calls.hold`)

A task never gates the sequence. A team can still opt in, per campaign, to hold the
next e-mail while a call is due. The hold is a vendor-side pause with a **lease**: it ends
when the lease runs out (default 2 days), even if nobody logs an outcome.

```python
planner = HoldPlanner(lease=timedelta(days=2), resume_delay_days=1, enabled_campaigns={"101"})
hold, action = planner.on_task_open(task.task_id, SequenceRef("smartlead", "101", "5001"), now)
build_request(action)  # {"method": "POST", "path": "/campaigns/101/leads/5001/pause", ...}
hold, action = planner.on_outcome(hold, ref, "voicemail", later)  # resume, delay 1 day
planner.expire(open_holds, now)  # lease over -> resume, no outcome needed
planner.reconcile(vendor_paused_refs, holds_by_ref, now)  # resume / foreign / missing
```

- **Per vendor, from their CLIs (research R6 2026-12-13):**
  - Smartlead pauses one lead in one campaign, resumes with `resume_lead_with_delay_days`,
    and stops with the per-campaign unsubscribe. The global unsubscribe is 06's
    suppression, not this.
  - lemlist `/leads/pause|start/{id}` always gets `campaignId`. A meeting keeps the lead
    paused there; not-interested is marked per campaign.
  - Instantly has no per-lead pause, so a hold there is `none` with
    `vendor_has_no_lead_pause`, and a stop is a campaign-lead `lt_interest_status`
    (2 meeting, −1 not interested / DNC).
- **Outcome decides the end:** `stop` hints (meeting, not interested, do-not-call) stop the
  lead in that campaign, with or without a hold; `continue` hints resume a held lead. A task
  cancelled by a stop fact ends the hold with **no** vendor call: the sequencer already
  stopped the lead, and a resume would undo that.
- **Reconcile never resumes what it does not own:**
  - A vendor-paused lead whose hold is released, or held past its lease, is resumed.
  - A paused lead with no hold record (someone paused it in the UI) is reported as
    `foreign` and left alone.
  - A hold the vendor does not show as paused is reported as `missing`.
- Planning only: `build_request` returns method / path / query / body. Nothing is sent from
  `calls.hold`.

**Stored with the task, sent from an outbox (0.0.17).** `HoldBook` collects the planner's
answers; `CallStore` writes the hold (one row per vendor + campaign + lead) and its vendor
request in the **same transaction** as the task change, so a crash cannot open a task and
lose its pause, or end a hold and lose its resume:

```python
with store.engine_and_holds() as (engine, book):  # one BEGIN IMMEDIATE ... COMMIT
    task = engine.ingest(event, lead).task
    hold, action = planner.on_task_open(task.task_id, ref, now, book.get(ref))
    book.apply(hold, action, task.task_id, now)    # hold row + outbox row (if a request)
store.expire_holds(planner, now)                   # lapsed leases -> resume queued
for item in store.claim_hold_actions(now):         # relay: oldest pending request per lead
    ...send item.request through 06's transport...
    store.finish_hold_action(item.id, "sent" | "retry" | "failed", now, error)
```

- **Order per lead:** the relay gets only the oldest `pending` request per sequence ref, so
  a resume never overtakes its own pause; a claimed head (another relay, lease
  `DEFAULT_CLAIM`) skips the whole ref until it is answered or the claim lapses.
- **Unknown answers are re-sent, bounded:** `retry` (timeout / 5xx / 429) keeps the request
  `pending` — pause / resume / stop set a state, so a second delivery does no harm — until
  `max_attempts` (5), then `failed`; `failed` is a definitive refusal. `hold_outbox("failed")`
  is the review list; a late answer for a finished request is refused, never reopens it.
- `load_holds()` is a read-only snapshot; `reconcile_holds(planner, vendor, campaign, paused,
  now, apply=)` compares one campaign's holds with the vendor's paused set.

**Through the API (0.0.18).** Holds are off unless `CALLS_HOLD_CAMPAIGNS` is set
(comma-separated campaign ids, or `*`; `CALLS_HOLD_LEASE_HOURS` 48,
`CALLS_HOLD_RESUME_DELAY_DAYS` 0). Then:

- an events item may carry `sequence: {vendor, campaign_id, lead_id}`; a `created` or
  `appended` task holds that campaign (`hold` in the decision says `pause` or why not);
- the outcome route ends every hold the task placed (a meeting after the lease ran out
  still stops the lead in that campaign) and lists them in `holds`;
- an Aircall tag that closes the task (`applied`) ends its holds the same way, in the same
  transaction as the task change and the webhook's dedupe key, so a redelivered
  `call.tagged` never queues a second resume / stop; `callback`, `needs_review`,
  `unmatched` and `late` leave the hold alone, and the result lists `holds` only when holds
  are on (0.0.21);
- an AI-voice event that closes the task (`ai_voice_agent.ended` with a mapped end reason,
  or a `.summary` stop answer: `applied`) or stops its lead after a weaker close (a summary
  `stopped`, e.g. not interested after `answered` -> connected resumed it) ends the task's
  holds with that outcome inside the same `apply_voice_webhook` transaction — attempt, task,
  hold, outbox row and the event key together — so a redelivered or replayed
  (`/v1/calls/aircall/deferred/replay`) event never queues a second resume / stop;
  `callback`, `needs_review`, `recorded`, `unmatched` and `late` (a summary after a stop
  close) leave the hold alone (0.0.22);
- a stop fact (`cancelled` decision) ends the task's holds with no vendor request;
- the relay calls `POST /v1/calls/holds/expire`, then `POST /v1/calls/holds/outbox/claim`,
  sends each `request` with the sequencer's credentials and posts the answer to
  `…/outbox/{id}/result`: its own verdict (`result: sent | retry | failed`) or just the
  vendor's `status_code` (`null` = no answer), which the service classifies with
  `calls.hold.relay_result` — 2xx `sent`; no answer, 408 / 425 / 429 or 5xx `retry` (a
  re-send is safe: pause / resume / stop set a state); any other 4xx `failed`, for review
  (0.0.20).

**The n8n relay (0.0.20).** [`n8n/hold-relay-tick.json`](n8n/hold-relay-tick.json) runs
every 5 minutes: expire → claim (`limit` 4) → nothing due? ping → one item per request →
Switch by vendor → one HTTP Request node per sequencer with its own n8n credential
(Smartlead **Query Auth** `api_key`, lemlist **Basic Auth** with an empty user and the key as
password, Instantly **Bearer Auth**), method / path / query / body taken from the item →
post the status code back → count `sent` / `retry` / `failed` / `unreported`.

- Vendor calls never retry in n8n and never fail the run (`onError: continueRegularOutput`,
  `neverError`): every answer, or its absence, goes to the service, which owns the attempt
  count (5 unknown answers → `failed`).
- `limit` × (vendor timeout 15 s + result timeout 10 s) stays under the 2-minute claim, so
  the next tick cannot claim a request this one still holds; the test checks the sum.
- A vendor with no branch (the Switch fallback) is reported `failed`, never dropped — a
  dropped item would be claimed again forever.
- The error text sent back is `HTTP <code>` only (a vendor body can echo the lead's
  e-mail); the alert carries counts and the review link (`…/holds/outbox?state=failed`).
- A tick that ran pings 09's watchdog check `calls-hold-relay` (configure
  `period_seconds: 300, grace_seconds: 900`); 401 / 422 / 503 (holds off) / 5xx from the
  service go to Stop and Error.
- Checked offline only: the structure, the expressions' Python mirrors and the service's
  answers in `tests/test_n8n_hold_relay.py`. Not run in a live n8n and not sent to any
  sequencer; the node parameter names were read from `n8n-nodes-base` 3.7.5.

Aircall tags (0.0.21) and AI-voice end reasons / summaries (0.0.22) also end holds.

**Reconcile against Smartlead's paused leads (0.0.26, `calls.smartlead_paused`).** The
caller (n8n or the 06 adapter) pages `GET /campaigns/{id}/leads?status=PAUSED&offset=&limit=100`
(`paused_page_request`) and posts every page body with its offset to
`POST /v1/calls/holds/reconcile/smartlead`. `read_paused_pages` accepts only a complete
read — pages from offset 0 with no gap, a `total_leads` that does not move, the read
ending on a short page or at `total_leads`, every row with `lead.id` and `status` — and
otherwise the route answers 422 and changes nothing. Each row's own `status` is checked,
so a server that ignored the filter cannot make in-progress leads look paused. Only that
campaign's holds are compared; a ref with a request still `pending` in the outbox is
returned as `in_flight` (never re-queued, never reported missing). `apply: false` (default)
reports `resume` / `foreign` / `missing`; `apply: true` queues the resumes and releases a
lapsed lease in one transaction. Shapes come from Smartlead's reference as summarised by a
web search on 2026-12-28 (host unreachable) and `@smartlead/cli` 0.1.0; no live Smartlead
call was made.

Which campaigns to read (0.0.27): `GET /v1/calls/holds/reconcile/smartlead/campaigns`
lists every campaign with a Smartlead hold that is `held`, or ended within
`?ended_within_days=` (30), each with its first page request and `page_limit`. The list is
taken from the stored holds, not `CALLS_HOLD_CAMPAIGNS`: that setting is not per vendor,
can be `*`, and a campaign dropped from it may still hold leads whose resume never landed.

**The n8n reconcile schedule.**
[`n8n/hold-reconcile-smartlead.json`](n8n/hold-reconcile-smartlead.json) runs every 6
hours: list the campaigns → one at a time (Loop Over Items, batch 1) read every paused
page with the HTTP Request node's own pagination (`offset = $pageCount * 100`; n8n core's
pagination helper starts `$pageCount` at 0, read 2026-12-29) behind a Smartlead Query Auth
credential, stopping on a non-200, a short page or `total_leads` reached, at most 50 pages
→ post the pages whole to the reconcile route → count per campaign. A failed page fails
the campaign's read and nothing is posted; a read the service refuses (422) is reported
as `incomplete`. `apply` in Config is `false` (report only) until the owner turns it on;
then resumes go to the outbox and `hold-relay-tick.json` sends them. The alert fires on a
failed or refused campaign, any `missing` hold, or (report only) anything to resume, and
carries counts and campaign ids only. Checked by `tests/test_n8n_hold_reconcile.py`: the
stop rule, Code nodes and IF rules mirrored in Python and run against the routes with a
fake Smartlead; never imported into a live n8n and never sent to Smartlead.

**lemlist's paused read (0.0.28).** `GET /v1/calls/holds/reconcile/lemlist/campaigns` and
`POST /v1/calls/holds/reconcile/lemlist` do the same for lemlist holds, from every page of
`GET /campaigns/{id}/leads/?state=paused&offset=&limit=100` (basic auth). lemlist pages are
bare lists of leads; each row's own `isPaused` decides (`false` rows are counted as
`not_paused`, never resumed), a row without `_id` or a boolean `isPaused` refuses the read,
and since there is no total to compare, the read ends only on a short page (a full last
page needs the empty one after it) and a lead seen on two pages means the set moved under
offset paging: refused with 422, nothing changes. A resume goes out as
`POST /leads/start/{id}?campaignId=`. The shape comes from `@corsair-dev/lemlist` 0.1.0 on
npm (request builder + response schema); developer.lemlist.com did not resolve from the
build environment on 2026-12-30, so lemlist's own reference was not opened and no live
lemlist call was made.

**The lemlist reconcile schedule (0.0.29).**
[`n8n/hold-reconcile-lemlist.json`](n8n/hold-reconcile-lemlist.json) is the same pass as
the Smartlead one, as its own workflow rather than a branch of it, so a lemlist credential
or API fault (Stop and Error) never takes the Smartlead pass down with it, and each has its
own watchdog check (`calls-hold-reconcile-lemlist`). The read sits behind an n8n Basic
Auth credential (user empty, the lemlist API key as password) and pages with
`offset = $pageCount * 100`; lemlist pages carry no total, so pagination stops only on a
non-200, a body that is not a list or a short page — a campaign whose paused set is an
exact multiple of 100 costs one extra, empty request. A lead paused during the read shows
up twice under offset paging and the service refuses the read (422, `incomplete`); a lead
resumed during the read can shift one row past the reader unseen, which can only show up
as a `missing` alert or a resume left for the next pass, never as a wrong resume. Checked by
`tests/test_n8n_hold_reconcile_lemlist.py` the same way as the Smartlead schedule (mirrors
of the stop rule and Code / IF nodes run against the routes with a fake lemlist); never
imported into a live n8n and never sent to lemlist.

### Persistence (`calls.store`)

`CallStore(path)` keeps tasks, seen event keys, the events still inside the trigger window,
stopped leads and the phone map in one SQLite file (WAL), so a restart neither re-opens a task
for a redelivered webhook nor calls a lead who unsubscribed before it.

```python
store = CallStore("calls.db")
with store.engine() as engine:  # BEGIN IMMEDIATE ... COMMIT
    engine.ingest(event, lead)
plan = plan_queue_sync(store.load_engine().tasks.values(), live_queues, store.load_phone_map(), now)
# ... apply plan.add / plan.remove at the dialer, then:
with store.phone_map() as phone_map:
    phone_map.apply(plan)
```

- Each `with` block is one write transaction taken with `BEGIN IMMEDIATE`: a second process
  waits up to `busy_timeout` and then fails with `sqlite3.OperationalError`, never
  overwrites. An exception inside the block rolls everything back (the event is not even
  marked seen, so it can be retried).
- Only changed task rows are written; seen keys are insert-only; stops are never lifted.
- `prune_events(as_of)` deletes events older than the trigger window; seen keys stay.

### API (`calls.api`)

`uvicorn --factory calls.api:app_from_env` (`CALLS_API_TOKEN` required — the app refuses to
start without it; `CALLS_DB_PATH`, default `calls.db`). Bearer token on every route but
`/healthz`.

| Route | Does |
|---|---|
| `POST /v1/calls/events` | `{items: [{event, lead}]}` (≤ 1000) → one decision per item (`created`, `appended`, `cancelled`, `skipped`, `duplicate_event`, …) plus `rejected` items (naive time, unknown kind, lead id mismatch) and `counts`; the valid items are ingested in one transaction |
| `GET /v1/calls/tasks` / `/{task_id}` | tasks filtered by `state`, `rep_id`, `lead_id` |
| `POST /v1/calls/tasks/{id}/outcome` | `{outcome, at}` → task + `sequence_hint` (`stop` / `continue`) + `holds` ended (resume / stop queued) |
| `POST /v1/calls/tasks/{id}/callback` | `{at, callback_at}` (past the attempt cap the task closes as `max_attempts`) |
| `POST /v1/calls/tasks/{id}/reassign` | `{rep_id, at}` |
| `POST /v1/calls/queue/plan` | `{as_of, queues: {rep: [{id, number, called, created_at}]}}` → `released` (due callbacks moved back to CALL) and the plan: `add`, `remove` (with reason), `map_upserts`, `conflicts`, `awaiting_outcome`, `foreign` |
| `POST /v1/calls/queue/commit` | `{rows}` → the map rows written; a row is rejected unless its task exists and it matches that task's lead and phone |
| `POST /v1/calls/queue/sync` | `{as_of?}` → one Aircall Power Dialer tick (the CLI's report, `counts` included); 409 while another tick holds the lock; 503 until the Aircall sync is configured |
| `POST /v1/calls/aircall/webhooks/check` | `{apply?}` → is the Aircall intake hook still on: `findings` (`ok`, `disabled`, `reenabled`, `not_confirmed`, `events_drift`, `missing`, `duplicate`), `other_disabled` ids, `alert`; `apply` re-enables a disabled intake hook; 503 until `CALLS_AIRCALL_WEBHOOK_URL` / `_EVENTS` and the Aircall sync are set |
| `POST /v1/calls/voice/dispatch` | `{as_of?, limit?, contexts?}` → one AI-voice tick (see above) plus `deferred_replay` counts; 503 until voice is configured |
| `POST /v1/calls/aircall/deferred/replay` | AI-voice events parked during a claimed send → applied; `counts` per action (`deferred` = still claimed, kept; `duplicate` = processed meanwhile, dropped); 503 until voice is configured |
| `GET /v1/calls/voice/attempts` | `?state=&limit=` → the voice attempt ledger with `claimed` per row |
| `GET /v1/calls/holds` | `?state=&task_id=` → stored e-mail holds; 503 while holds are off |
| `GET /v1/calls/holds/outbox` | `?state=pending\|sent\|failed&limit=` → queued vendor requests (`failed` = review) |
| `POST /v1/calls/holds/expire` | `{as_of?}` → lapsed leases released, resumes queued |
| `GET /v1/calls/holds/reconcile/smartlead/campaigns` | `?ended_within_days=30` → `campaigns: [{campaign_id, holds: {held, released, stopped}, request}]`, `page_limit`; 503 holds off |
| `POST /v1/calls/holds/reconcile/smartlead` | `{campaign_id, pages: [{offset, body}], apply?, as_of?}` → `read`, `resume`, `in_flight`, `foreign`, `missing`, `queued`; 422 incomplete read, 503 holds off |
| `POST /v1/calls/holds/outbox/claim` | `{limit?}` → requests to send now: oldest pending per lead, claimed for 2 min by the server's clock |
| `POST /v1/calls/holds/outbox/{id}/result` | `{result: sent \| retry \| failed, error?}` or `{status_code: int \| null, error?}` (classified by the service); exactly one of the two, else 422; 404 unknown, 409 already finished |
| `POST /v1/calls/voice/attempts/{key}/resolve` | `{resolution: not_placed \| adopt, note, call_id?, provider_status?}` → the resolved attempt; 404 / 409 / 422 |

- **Plan, then commit.** Planning writes nothing to the phone map. The workflow makes the
  dialer calls and posts back only the `map_upserts` of reps whose add succeeded; a failed
  add is simply planned again next tick. A row is still written for a task that closed in
  between (the number *is* in the queue), so the next plan removes it as `task_closed`
  instead of leaving it as an unremovable `foreign` entry.
- **Status codes** for n8n's HTTP Request node: 200 when processed (a batch with rejected
  items included); 404 unknown task; 409 a move the task does not allow — e.g. an outcome
  posted after the lead unsubscribed mid-call (the task is already `cancelled` and stays
  so); 422 unknown outcome, naive time, callback not after `at`; 401 wrong token. A failed
  request changes nothing (one store transaction per request).

### Aircall queue client (`calls.aircall`)

`sync_queues(store, client, user_ids, as_of)` is one schedule tick without n8n in between:
release due callbacks -> `GET` every rep's Power Dialer queue -> `plan_queue_sync` ->
`DELETE` removals, then `POST` adds in chunks (`chunk_size` 50) -> write map rows.
`user_ids` maps the lab's rep ids to Aircall user ids. Auth: `basic_auth(api_id,
api_token)` or `"Bearer <oauth token>"`. The HTTP transport is a `send(HttpCall) ->
HttpResponse` protocol (offline tests use an in-memory fake Aircall).

- **No map row for an add that did not succeed.** A rejected (4xx), unknown or not-attempted
  add commits nothing, so the next tick plans it again. A `POST` answered 5xx or timing out
  after sending is `unknown` and **never re-sent**: the next tick reads the queue and adopts
  the entry if it landed, or adds it if it did not — a lead is never put in the queue twice.
- **A queue that cannot be read gets no adds** (`unread`: no user id, 404, malformed body,
  rate limit). The planner treats a missing queue as empty, so adding to it would duplicate.
- **Retries:** `GET` / `DELETE` retry on 408 / 425 / 429 / 5xx and transport errors with
  1 s, 2 s, 4 s backoff; `POST` only on 429 or when the request surely never left. A
  `DELETE` answered 404 counts as removed. A response without a `numbers` list is an error,
  never an empty queue.
- **Rate limit:** calls paced at 0.5 s (120 / min); a 429 waits `Retry-After` (seconds or
  HTTP date) or 60 s when absent. A wait over `max_wait_seconds` (90) is not slept: the run
  stops and every remaining call is reported `not_attempted` (the limit is per key).
- `meta.next_page_link` is followed if present (up to 50 pages), only on the API's host.

### Aircall webhook health (`calls.aircall_webhooks`, 0.0.30)

Aircall retries a failing delivery (non-2xx or over 5 s) up to 50 times, then **switches the
webhook off**. It turns the hook back on by itself only if a delivery succeeds within about
12 h. After that, the intake stays silent: no `call.tagged` and no `ai_voice_agent.*`, so
tasks and e-mail holds wait for dispositions that never arrive (research R6 2026-12-22).
`check_webhooks(client, ExpectedWebhook(url, events), apply=False)` reads `GET /v1/webhooks`
(≤ 50 per page, `meta.next_page_link` on the same host) and judges the lab's hook by its
delivery URL:

- `active: false` → `disabled`. With `apply` the check sends
  `PUT /v1/webhooks/{id} {active: true, events: <configured list>}`. It never sends a PUT
  without `events`, because Aircall then subscribes the hook to every event. The hook is
  `reenabled` only when the answer shows it active with exactly those events. Any other
  answer is `not_confirmed`. A 5xx or timeout after the PUT stays `disabled` (`unknown`)
  and is not re-sent, because the next check reads the hook again;
- an active hook whose events differ from the configured list → `events_drift`, with the
  missing and extra names. This is only reported, so a human sees the change before the
  list is overwritten;
- no hook at the URL → `missing`. The check does not create one, because creating issues
  a new token that the intake must be given. Several hooks at the URL → `duplicate`, because
  every event then arrives twice;
- disabled hooks of other integrations are listed by id in `other_disabled` and never
  touched. A failed or rate-limited read → `unread`, never healthy;
- every list row carries the hook's `token`, the intake's shared secret. It is dropped while
  parsing and never reaches a report. `alert` is true for anything but one healthy hook,
  a re-enable included.

The field names come from the w6w Aircall app's source (developer.aircall.io was
DNS-blocked), and the check has not been run against a live Aircall account. Env:
`CALLS_AIRCALL_WEBHOOK_URL` (the URL Aircall delivers to) and `CALLS_AIRCALL_WEBHOOK_EVENTS`
(comma-separated, the list the hook was created with). The Aircall API credentials are the
queue sync's.

`n8n/aircall-webhook-health.json` runs the check every 6 h. Aircall re-enables a disabled
hook by itself only within about 12 h, so the check catches a disable while that window is
still open. A 200 answer with `ok` pings the 09 watchdog. Anything else sends an alert with
the finding kinds, hook ids and event names, then pings. A 401 / 503 / 5xx stops the
workflow, and the Error Workflow reports it. `apply_reenable` in the Config node is `false`
(report only) until a first run shows the right hook. Configure the watchdog once:
`PUT /v1/watchdog/checks/calls-aircall-webhooks {period_seconds: 21600, grace_seconds: 7200}`.

### HTTP transport and the sync CLI (`calls.transport`, `calls.cli`)

`UrllibTransport` is the real `send()` (stdlib, no dependency): every status comes back as a
response, **redirects are never followed** (urllib would turn a redirected `POST` into a
body-less `GET` and report the add as done), only DNS failure / connection refused / TLS
certificate errors count as "never left" (so a timed-out add stays `unknown`), errors carry
method + URL without query string and never a header. `Content-Type: application/json` is
sent on `GET` / `DELETE` too, as the `aircall-api` 2.1.0 client does because some Aircall
endpoints reject a body-less request without it.

```bash
CALLS_DB_PATH=calls.db \
CALLS_AIRCALL_API_ID=... CALLS_AIRCALL_API_TOKEN=... \
CALLS_AIRCALL_USER_MAP='{"rep-a": 101, "rep-b": 102}' \
calls-sync-queues            # or python -m calls.cli [--as-of ISO] [--chunk-size 50]
```

OAuth partners set `CALLS_AIRCALL_ACCESS_TOKEN` instead (both schemes at once is refused).
The rep -> Aircall user map must be a JSON object of positive integers, and **one Aircall
user on two reps is refused**: both reps would read and rewrite one queue and each tick
would delete the other's lab-managed numbers. Output is one JSON report (`added`,
`add_failed` with status, `removed`, `unread`, `map_written`, `rate_limited_for`,
`needs_review` with conflicts / awaiting-outcome / foreign entries). Exit `0` = everything
planned was done, `1` = something needs a look (alert on it; the next tick replans from the
live queues, so do not retry), `2` = configuration error, nothing called, `3` = another
tick holds the lock, nothing read or called. Foreign entries and conflicts are review items
and do not fail the tick. The report also carries `counts` (numbers of each list, no phone
numbers) for alert channels.

### One tick at a time, and the n8n schedule (`calls.ticklock`, `n8n/queue-sync-tick.json`)

Two ticks that overlap — the schedule firing while a slow tick still waits out a 429, or
cron and n8n both running it — would both read a queue without the number and both add it,
so the rep's dialer holds the lead twice. Every tick (CLI or API) takes a non-blocking
`flock` on `<db>.sync-lock`; the second one gives up at once (`TickBusy`: CLI exit 3, API
409) without reading or calling anything. The kernel drops the lock when the holder dies,
so a crashed tick leaves no stale lock. POSIX only.

n8n 2.x no longer loads the Execute Command node unless `NODES_EXCLUDE` is changed (its
default lists `n8n-nodes-base.executeCommand` — n8n `nodes.config.ts`, read 2026-12-10), so
the workflow calls the API instead of the CLI. Set `CALLS_AIRCALL_USER_MAP` and the Aircall
credentials (the CLI's variables) next to `CALLS_API_TOKEN` and the route is enabled
(503 until then; a bad Aircall config stops the app at start-up).

```
Every 5 minutes -> POST /v1/calls/queue/sync {} (Header Auth, full response, never error,
                   timeout 240 s, no retry)
  200, ok: true   -> heartbeat ping to 09's watchdog (calls-queue-sync)
  200, ok: false  -> alert with counts + unread rep ids only (no phone numbers) -> heartbeat
  409 busy        -> no-op; no ping, so a lock held past the grace becomes a watchdog alert
  anything else   -> Stop and Error -> the error workflow (09 error-alert) alerts
```

The tick time is the service's clock (`as_of` may still be posted, with an offset). Watch it
in 09: `PUT /v1/watchdog/checks/calls-queue-sync {"period_seconds": 300, "grace_seconds": 900}`.

### Dispositions from Aircall tags (`calls.dispositions`)

`POST /v1/calls/aircall/webhook` takes Aircall `call.tagged` and `call.ended` events. Aircall
sends no signature and no custom header: the body carries the webhook's `token`, which is
compared in constant time (`CALLS_AIRCALL_WEBHOOK_TOKEN`; the route answers 503 only while
no token is set — with a token but no tag map, `call.*` events get 200 `ignored`, so a
half-configured service does not burn the webhook's 50-failure budget). Facts from the hookdeck `aircall-webhooks` skill (read
2026-12-07; developer.aircall.io unreachable from the run environment): 5 s timeout,
at-least-once and unordered delivery, retries then auto-disable on repeated failures. So
every authenticated request gets a 200 with what happened in `action`:

| `action` | When | Changes |
|---|---|---|
| `applied` | one mapped outcome, number in the phone map, task open | task `done` + `sequence_hint` |
| `callback` | tag mapped to `callback` | task to `callback`, `callback_at` = call end + `CALLS_CALLBACK_AFTER_HOURS` (24) |
| `needs_review` | no mapped tag; tags mapping to different outcomes; `callback` on a task already waiting; the call's agent is not the task's rep (below) | nothing |
| `unmatched` | `raw_digits` anonymous or not in the phone map | nothing |
| `late` | the task already closed (lead booked by e-mail, unsubscribed) | nothing |
| `no_tags` / `ignored` / `rejected` | untagged call / other event / unusable payload | nothing |

- **Tag map** (`CALLS_AIRCALL_TAG_MAP`, JSON `{"Meeting booked": "meeting", "Call back":
  "callback", ...}`): account tags onto the closed outcome set; names match
  case-insensitively; a map pointing at an unknown outcome or one tag at two outcomes
  refuses to load. Extra unmapped tags next to a mapped one are returned as `ignored_tags`.
- **Dedupe** on call id + event + `ended_at` + sorted tag ids, stored with the result in the
  same transaction as the task change (`CallStore.once`): a redelivery returns the first
  result with `duplicate: true`; a tag added later is a new delivery. If applying fails,
  nothing is written and the next retry is processed.
- **Only the task's rep closes the task.** With `CALLS_AIRCALL_USER_MAP` set (the queue
  sync's rep -> Aircall user map), the call's `data.user.id` — the agent who made or took the
  call — must be the Aircall user of the task's rep. A colleague who rang the same number,
  a call made before the task was reassigned, a call without a `user`, or a rep with no
  Aircall user goes to `needs_review` with `reason`, `rep_id` and `call_user_id`; the
  rep's own call later still applies. Without the map the check is off. Aircall tags carry
  no tagger, so the call's agent stands in for "who tagged" (field names from the typed
  `@leafwell/aircall-client` 0.0.8 `Call`, read 2026-12-11; a transferred call is checked
  against `user` only).
- The outcome's time is the call's `ended_at` (envelope `timestamp` if absent), not the
  time the webhook arrived.

## Run it

```bash
pip install -e ".[dev]"   # or ".[api]" to serve
pytest -q
```

## Limits

- `CallStore` loads the whole state per transaction — fine for thousands of leads, not for
  millions; there is no per-lead loading or schema migration yet.
- The Aircall client was never run against a live account: endpoint shapes come from the
  third-party `aircall-api` 2.1.0 client (read 2026-12-03 and 2026-12-08), the 120 / min
  limit and 60 s block from a search summary of Aircall's best-practices page
  (developer.aircall.io unreachable from the run environment). Whether Aircall sends
  `Retry-After`, paginates this list, caps numbers per `POST`, or answers 404 for a user
  without a dialer campaign is unconfirmed; a missing campaign is reported as `unread`, not
  created.
- Opens are a weak signal (privacy proxies pre-fetch images); thresholds are defaults, not
  measured values.
- The Aircall payload shape (`tags[]` as `{id, name}`, `raw_digits`, `ended_at`) comes from a
  third-party skill and the R6 client read, not from a live delivery; the intake does not
  check that the tagging user is the task's rep.
- The transport, CLI and sync route are tested against a local HTTP server, not Aircall; the
  n8n workflow is checked for structure and its IF rules are fed the route's real answers,
  but it was not imported into a running n8n. A tick still running when n8n's 240 s
  timeout hits keeps going in the service; the next one gets 409.
- The voice claim lease is wall-clock time from `as_of`; hosts with skewed clocks sharing
  one database could shorten it. SQLite only, like the rest of the store.
- Consent (opt-in / legitimate-interest evidence per lead) is not checked before AI-voice
  calls yet; calling hours and DNC are.
