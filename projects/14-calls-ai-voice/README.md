# 14 · Calls & AI voice

**The pain:** engaged leads never get a call, or the whole sequence stalls waiting for one.
A "call" step inside the sequence blocks every lead behind it when reps cannot keep up; a
call list kept beside it in a sheet drifts — leads who booked or unsubscribed still get
rung, the same number sits in a rep's dialer twice, and when the call ends nobody can tell
which lead it was, because the dialer queue holds only a phone number.

Status: **0.0.3** (2026-12-07) — call-task engine, dialer-queue sync plan, a SQLite store
for both, a FastAPI service over the store and an Aircall tag -> outcome intake; offline
tests. No n8n workflow or voice-agent adapter yet.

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
| `POST /v1/calls/tasks/{id}/outcome` | `{outcome, at}` → task + `sequence_hint` (`stop` / `continue`) |
| `POST /v1/calls/tasks/{id}/callback` | `{at, callback_at}` (past the attempt cap the task closes as `max_attempts`) |
| `POST /v1/calls/tasks/{id}/reassign` | `{rep_id, at}` |
| `POST /v1/calls/queue/plan` | `{as_of, queues: {rep: [{id, number, called, created_at}]}}` → `released` (due callbacks moved back to CALL) and the plan: `add`, `remove` (with reason), `map_upserts`, `conflicts`, `awaiting_outcome`, `foreign` |
| `POST /v1/calls/queue/commit` | `{rows}` → the map rows written; a row is rejected unless its task exists and it matches that task's lead and phone |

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

### Dispositions from Aircall tags (`calls.dispositions`)

`POST /v1/calls/aircall/webhook` takes Aircall `call.tagged` and `call.ended` events. Aircall
sends no signature and no custom header: the body carries the webhook's `token`, which is
compared in constant time (`CALLS_AIRCALL_WEBHOOK_TOKEN`; the route answers 503 until it and
a tag map are configured). Facts from the hookdeck `aircall-webhooks` skill (read
2026-12-07; developer.aircall.io unreachable from the run environment): 5 s timeout,
at-least-once and unordered delivery, retries then auto-disable on repeated failures. So
every authenticated request gets a 200 with what happened in `action`:

| `action` | When | Changes |
|---|---|---|
| `applied` | one mapped outcome, number in the phone map, task open | task `done` + `sequence_hint` |
| `callback` | tag mapped to `callback` | task to `callback`, `callback_at` = call end + `CALLS_CALLBACK_AFTER_HOURS` (24) |
| `needs_review` | no mapped tag; tags mapping to different outcomes; `callback` on a task already waiting | nothing |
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
- No vendor calls: the Aircall shapes come from a third-party client read on 2026-12-03,
  not from developer.aircall.io (unreachable from the run environment) or a live account.
  The API's rate limit (429 + `Retry-After`) is not handled here; that is project 09's job.
- Opens are a weak signal (privacy proxies pre-fetch images); thresholds are defaults, not
  measured values.
- The Aircall payload shape (`tags[]` as `{id, name}`, `raw_digits`, `ended_at`) comes from a
  third-party skill and the R6 client read, not from a live delivery; the intake does not
  check that the tagging user is the task's rep.
- No n8n workflow yet: the schedule that pulls live queues, applies the plan at Aircall and
  commits the map rows is the next step.
- Consent / calling-hours rules and the AI voice path (async create, idempotency key,
  webhooks, outcome vocabulary) are the next ROADMAP items, not built yet.
