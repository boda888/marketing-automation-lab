# R9 · Live n8n check: retries, concurrency, dedupe history, error-workflow payload (2026-12-16)

## Question
Earlier R9 notes (2026-11-01, 2026-11-12) predicted how n8n's Retry On Fail, HTTP Request
concurrency / Batching, "Remove Items Processed in Previous Executions" and error workflows
behave, from reading the source only. What does a running n8n actually do when it pushes
leads to a vendor that fails, throttles or is slow?

## Findings
**Setup (what was really run).** n8n **2.49.9** (npm `stable` tag; the npm package says
it is deprecated since v3 and only gets security fixes, v3 ships as the Docker image)
on Node 24.24.0 from npm, SQLite, regular mode, started locally in the run's sandbox on
2026-12-16. Docker had no daemon, so v3 and queue mode were **not** tested. Workflows:
Webhook → Code (one item per lead) → HTTP Request 4.2 POST to a local Python mock vendor
that logs every request with start / end time and fails chosen ids (500, or 429 with
`Retry-After: 30`). The workflows were imported with `n8n import:workflow` and published with
`n8n publish:workflow`. Lead ids were plain numbers, no real data.

| Check | Observed on 2.49.9 |
|---|---|
| Retry On Fail (3 tries, 1,000 ms), 5 leads, lead 3 fails **once** | all 5 leads sent again on try 2: leads 1, 2, 4, 5 delivered **twice** |
| Same, lead 2 answers **429 + `Retry-After: 30`** every time | 3 tries at +0 s, +1.0 s, +2.0 s; `Retry-After` ignored; leads 1, 3, 4 delivered **3 times**; the execution fails after ~2 s |
| HTTP Request, no Batching option, 10 / 50 leads, vendor takes 1 s | requests are not sent one after another: 10 leads done in 2.1 s, 50 in ~5 s (8–15 in flight at once against a mock that itself limits accepts, so the true n8n ceiling was not measured) |
| Batching 1 item / 300 ms, vendor takes 1 s | one request **started** every ~302 ms, but each next one started before the previous answered: ~3–4 in flight. Batching paces start times, it does not cap concurrency |
| Remove Duplicates "seen in previous executions", History Size 5 | `[1,2,3]` → 3 pushed; `[1,4]` → only 4; lead 99 → push fails (500) → resend 99 → **dropped**, never pushed again (key recorded before the push) |
| Same node once the store is full | did **not** fail: keys are evicted oldest first. After 5 newer keys, leads 1 and 2 were pushed **again** |
| Same node, one execution with 6 new keys > History Size 5 | node error "The number of items to be processed exceeds the maximum history size" |
| Error workflow set, error workflow **not published** | failed execution logged `Workflow "…" is not active and cannot be executed`; **no alert ran** and nothing visible in the UI flow |
| Error workflow published, lead 3 of 4 gets 500 | Error Trigger item has `execution.error.context.itemIndex: 2` and `context.request` with the **failing lead's request body**, method, URL; `execution.error.node.parameters` with the full node config; `executionContext.triggerNode` |
| Same, Authorization header typed into the node's Header Parameters | `context.request.headers.authorization` shown as `**hidden**`, but `node.parameters.headerParameters[0].value` carried the token **in clear text** |
| Same failing lead with "On Error: Continue (using error output)" | execution status success, other leads pushed, error workflow **not** run |

So three statements in earlier notes were wrong or incomplete:
1. "Remove Duplicates errors when the history is full" (2026-11-01 note, STACK row): wrong
   on 2.49.9. It evicts the oldest keys and only fails when **one execution** brings more
   new keys than History Size. The real risk is the opposite: old leads silently become
   "new" again and get re-pushed once enough newer keys arrive.
2. "The error workflow carries no items" (2026-11-01): incomplete. For an HTTP Request
   node error it carries the failing item's index and request (body = lead data), plus the
   node's parameters, which include any secret typed inline instead of stored as a
   credential. It still carries no other items and nothing for errors routed to an error
   output.
3. Not covered before: with n8n's publish model (2.x), an error workflow that was saved but
   never published does not run at all. The only trace is a server log line.

Make / Zapier / Clay pricing at 2,000+ records stays open: make.com, zapier.com, n8n.io
and clay.com were not reachable from the run environment (DNS refused / proxy 403,
2026-12-16). So were `api.instantly.ai` and `developer.instantly.ai`, so the Instantly
`skip_if_in_*` default question also stays open.

## Apply
- Turn Retry On Fail off on every node that creates or sends (sequencer add-lead, CRM
  create, dialer call create). One flaky lead re-sends the whole batch, and a 429 makes it
  2–3× worse. If you need retries, loop one lead per item (Loop Over Items, batch 1) and
  retry inside the loop.
- Don't use HTTP Request Batching as a rate limit for slow vendors: it spaces start times
  only. For "max N in flight", use Loop Over Items + a Wait, or a shared budget service.
- Remove Duplicates "seen in previous executions": put it after the push succeeds, not
  before. Set History Size above the lifetime volume of the campaign (default 10,000), and
  don't run one batch larger than it. Otherwise old leads come back as new.
- After you set a workflow's Error Workflow, **publish** the error workflow and test it by
  failing a production execution. Saving it is not enough on n8n 2.x.
- Store vendor keys as n8n credentials (Header Auth), never in Header Parameters, and send
  only selected fields to Slack / Telegram from the Error Trigger. The raw item contains
  the lead's request body and any inline key.

## Lab impact
- 09 `reliability.alerts` should read `execution.error.context.itemIndex` and name the
  failing input item in the alert text, still without lead data. The docs that say the
  payload "carries no items" get corrected. A sanitised payload captured from this run
  becomes a test fixture.
- 09 workflow hygiene (ROADMAP 09, `check_repo.py`): add a rule that refuses literal
  `Authorization` / API-key values in HTTP Request header or query parameters.
- STACK n8n row and ROADMAP 09 wording corrected: eviction instead of "errors when full",
  error workflow must be published.

## Sources
- https://registry.npmjs.org/n8n (dist-tags: latest 2.50.12, stable 2.49.9; deprecation message on 2.49.9) — opened 2026-12-16
- https://registry.npmjs.org/n8n/-/n8n-2.49.9.tgz — installed and run 2026-12-16; read `dist/workflows/workflow-execution.service.js` (`loadErrorWorkflowData`: published data required) and `dist/workflow-execute-additional-data.js`
- https://registry.npmjs.org/n8n-nodes-base/-/n8n-nodes-base-2.49.9.tgz — installed 2026-12-16; read `dist/nodes/HttpRequest/V3/HttpRequestV3.node.js` (batching sleep per `batchSize`, `Promise.allSettled` over all requests) and `dist/nodes/Transform/RemoveDuplicates/v2/RemoveDuplicatesV2.description.js`
- https://registry.npmjs.org/node-linux-x64/-/node-linux-x64-24.24.0.tgz — Node runtime for the run, 2026-12-16
- not reachable 2026-12-16 (DNS refused / proxy 403): www.make.com, help.make.com, zapier.com, n8n.io, www.clay.com, api.instantly.ai, developer.instantly.ai, api.n8n.io
