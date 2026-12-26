# R9 · n8n Wait under 65 s stays in the worker, longer waits park (2026-12-26)

## Question
Open since 2026-11-12: in queue mode, does a Wait node of less than 65 s stay on the worker,
or is every timed wait parked in the database as the Wait node's own source suggests? And
what does that mean for pacing loops (Loop Over Items → call → Wait) at outbound volumes?
Second, Instantly: does `POST /api/v2/leads` default the `skip_if_in_*` flags when omitted?

## Findings
Read from n8n source, not run. GitHub `master` is n8n 3.8.0 (`packages/cli/package.json`).
The published npm tarballs were checked for the same code: `n8n-core` 2.49.9 (the npm stable
run live on 2026-12-16), 2.50.19 (bundled by n8n 2.50.20, `latest`), 3.7.4 (`stable` of the
3.x line) and 3.8.1 (`beta`), and `n8n-nodes-base` 2.49.9 / 2.50.18 / 3.7.5. Docker was
not available (no daemon), so nothing was timed on a real queue-mode worker.

**The short-wait shortcut lives in core.** The 2026-11-12 note read only the Wait node and
concluded that "every timed wait goes through `putExecutionToWait`". That is true, but
`putExecutionToWait` itself (`BaseExecuteContext`, `n8n-core`) decides:

- `waitMs = max(waitTill − now, 0)`;
- if the caller says `acceptsResumeRequest: false` **and** `waitMs < MAX_IN_PROCESS_WAIT_MS`
  (`65_000`, exported by `n8n-workflow`), it calls `sleep(waitMs, abortSignal)` and
  returns. The execution keeps running in the same process. Nothing is written to the
  database, and the status never becomes `waiting`. Cancelling the execution ends the sleep
  early, and the step still returns its input. The source comment says why: "suspending a
  short wait costs a write and a reload, and the tracker polls too slowly to promise an
  on-time resume";
- otherwise it sets `runExecutionData.waitTill` and status `waiting`. The execution is
  saved and the process lets it go.

**Which Wait modes get the shortcut.** In the Wait node (identical in 2.49.9, 2.50.18 and
3.7.5), "After Time Interval" and "At Specified Time" pass `acceptsResumeRequest: false`
("give the user no resume URL"). "On Webhook Call" and "On Form Submitted" with a time
limit pass `true`, so they are **always** parked, even for 5 s.

**How a parked wait resumes.** `WaitTracker` runs only on the leader main. Every 60 s it
queries executions with `status = waiting` and `waitTill ≤ now + 70 s`
(`ExecutionRepository.getWaitingExecutions`). It sets a `setTimeout` for each, then
`startExecution` → a resume-attempt claim → load the full execution data → `WorkflowRunner`,
which in queue mode enqueues a new job for a worker. A wait just over 65 s is already inside
the 70 s look-ahead of the next poll, so it is not late by a whole poll. A parked execution
uses no worker slot while it waits, and it can resume on a different worker.

**What this means in queue mode.**
- A Wait < 65 s ("After Time Interval" / "At Specified Time") runs on the worker that is
  running the execution, and it **holds one of that worker's concurrency slots** for the
  whole wait. The default is 10 (`--concurrency`, or `N8N_CONCURRENCY_PRODUCTION_LIMIT`
  when set; the worker warns below 5).
- A pacing loop of 2,000 leads with Wait 2 s per lead holds one slot for ~67 minutes plus
  the call time. Ten such loops started together (ten campaigns on one schedule) fill a
  default worker, and webhook-triggered executions (replies, call outcomes) queue behind
  them.
- Waits ≥ 65 s cost a database write plus a full reload of the execution data on resume.
  That is cheap for one wait. It is not cheap per item in a loop over a large execution.
- Not read in source and not run: what happens to a sleeping execution when its worker
  restarts (Bull stalled-job handling). Nothing was persisted for the sleep, so treat it as
  lost or re-run, never as resumed.

**Instantly `skip_if_in_*` defaults (partial).** `developer.instantly.ai` and
`api.instantly.ai` were again not reachable from this session (proxy-refused / ENOTFOUND). The
official `@instantlyai/sdk` 1.0.0-beta.1 (still the only release, 2026-08-27) declares
`skip_if_in_workspace?`, `skip_if_in_campaign?` and `skip_if_in_list?` as optional booleans
on both the single-lead and the bulk body. The doc comments state no default value, and the
compiled client sends no default. So the server decides when a flag is omitted, and no
first-party text read so far says what it decides. The question stays open.

## Apply
- In n8n flows that pace vendor calls with a Wait inside Loop Over Items, keep the Wait as
  "After Time Interval" under 65 s (it stays in memory, and there is no database round-trip
  per item). Count the loop as one busy worker slot for its whole run. Stagger campaign
  schedules, or raise worker concurrency, so ten pacing loops cannot block reply webhooks.
- For waits of minutes or hours (a daily cap, a 429 with a long `Retry-After`), do not
  hold the execution. Stop the item, store it with `retry_at` (a sheet / table / DLQ row)
  and let a scheduled flow pick it up. A parked execution reloads its whole data on resume.
- A Wait "On Webhook Call" with a short time limit is always parked. If you use it as a
  "wait up to 30 s for the callback" step, expect a database write and a resume by the
  leader main, not an in-process wait.
- Instantly bulk adds: always send `skip_if_in_workspace` (or `skip_if_in_campaign`) on
  purpose. The official SDK documents no default, so omitting the flag leaves it to
  undocumented server behaviour.

## Lab impact
- 09 README: the `rate_max_wait_ms` = 60,000 paragraph cited the 65 s threshold from a docs
  search summary and guessed that it "lives in n8n core". It is now cited from core and
  says that such a wait holds a worker slot in queue mode. The 60 s default stays: waits
  under it stay in the process, and longer ones go to the DLQ with `retry_at`.
- The lab's workflows: `06 push-and-reconcile.json` waits 60 s in process (one slot per
  run), `08 write-and-route.json` waits 5 min (parked), and `09 retry-loop.json` waits
  `wait_ms` from `/v1/decide` (below 65 s in process, otherwise parked). No code change
  needed. The 2026-11-12 note gets a correction line.
- Research ROADMAP: the queue-mode Wait question is answered from source. A worker restart
  during an in-process sleep is added as an open question for a live (Docker) run.

## Sources
- https://raw.githubusercontent.com/n8n-io/n8n/master/packages/core/src/execution-engine/node-execution-context/base-execute-context.ts — opened 2026-12-26 (`putExecutionToWait`, in-process `sleep` below `MAX_IN_PROCESS_WAIT_MS`)
- https://raw.githubusercontent.com/n8n-io/n8n/master/packages/workflow/src/constants.ts — opened 2026-12-26 (`MAX_IN_PROCESS_WAIT_MS = 65_000`, `WAIT_INDEFINITELY`, `WAIT_FOR_SUB_EXECUTION`)
- https://raw.githubusercontent.com/n8n-io/n8n/master/packages/nodes-base/nodes/Wait/Wait.node.ts — opened 2026-12-26 (`acceptsResumeRequest` false for time interval / specific time, true for webhook / form with limit)
- https://raw.githubusercontent.com/n8n-io/n8n/master/packages/cli/src/wait-tracker.ts — opened 2026-12-26 (leader-only 60 s poll, `setTimeout`, resume claim, load and run)
- https://raw.githubusercontent.com/n8n-io/n8n/master/packages/@n8n/db/src/repositories/execution.repository.ts — opened 2026-12-26 (`getWaitingExecutions`: `waitTill ≤ now + 70 s`, status waiting)
- https://raw.githubusercontent.com/n8n-io/n8n/master/packages/cli/src/workflow-runner.ts — opened 2026-12-26 (queue mode → `enqueueExecution`)
- https://raw.githubusercontent.com/n8n-io/n8n/master/packages/cli/src/commands/worker.ts — opened 2026-12-26 (`--concurrency` default 10, `N8N_CONCURRENCY_PRODUCTION_LIMIT` overrides)
- https://raw.githubusercontent.com/n8n-io/n8n/master/packages/cli/package.json — opened 2026-12-26 (master = 3.8.0)
- https://registry.npmjs.org/n8n-core/-/n8n-core-2.49.9.tgz, …-2.50.19.tgz, …-3.7.4.tgz, …-3.8.1.tgz — opened 2026-12-26 (same `putExecutionToWait` shortcut in all four)
- https://registry.npmjs.org/n8n-workflow/-/n8n-workflow-2.49.7.tgz, …-2.50.15.tgz, …-3.7.3.tgz — opened 2026-12-26 (`MAX_IN_PROCESS_WAIT_MS = 65_000`)
- https://registry.npmjs.org/n8n-nodes-base/-/n8n-nodes-base-2.49.9.tgz, …-2.50.18.tgz, …-3.7.5.tgz — opened 2026-12-26 (Wait node flags)
- https://registry.npmjs.org/n8n/2.50.20 — opened 2026-12-26 (bundles `n8n-core` 2.50.19, `n8n-workflow` 2.50.15, `n8n-nodes-base` 2.50.18)
- https://registry.npmjs.org/@instantlyai/sdk/-/sdk-1.0.0-beta.1.tgz — opened 2026-12-26 (`skip_if_in_*` optional, no default documented or sent)
- https://developer.instantly.ai/api/v2/lead/createlead — not reachable (ENOTFOUND via WebFetch, proxy 403 via curl, 2026-12-26)
