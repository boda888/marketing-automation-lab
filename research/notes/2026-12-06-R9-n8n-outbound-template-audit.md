# R9 · What published n8n outbound templates set and skip: batching, retries, dedupe, webhook auth (2026-12-06)

## Question
Published n8n outbound templates (the n8n.io gallery, mirrored on GitHub): which of them set
HTTP Request Batching, Retry On Fail, continue-on-fail / error outputs, dedupe and webhook
auth, and what do the templates that push leads into a sequencer skip? Answers the R9 open
question on published templates. A side check covers the Instantly create-lead flags those
templates set or leave out.

## Findings
**Method.** `api.n8n.io` and `n8n.io` were blocked in this session (ENOTFOUND), so the
templates come from two GitHub mirrors, cloned and read as JSON. Nothing was run in n8n.
- `scrapernode/awesome-n8n-templates` at `e4ba8fa` (2026-10-24): n8n.io gallery templates
  as `workflow.json`, ids 466–21332. Scanned: all 2,217 templates in `lead-generation`,
  `lead-nurturing` and `crm`; 1 file did not parse.
- `Zie619/n8n-workflows` at `94007c1` (2026-06-24): an older collection of 2,061 workflows.
  Used only as a cross-check.

A template counts as "outbound" when a non-sticky-note node is a vendor node, or an HTTP
Request URL points to Instantly, Smartlead, lemlist, HeyReach, Apollo, Clay, HubSpot,
Pipedrive, Apify, Firecrawl, Hunter or Attio. That gives **504 templates** (HubSpot 215,
Apify 157, Hunter 43, Pipedrive 42, Apollo 41, Firecrawl 24, Instantly 20, lemlist 17,
HeyReach 8, Attio 6, Smartlead 5, Clay 1). Each template was then sorted by hand: **21
templates add leads to a sequencer** (Instantly 13, lemlist 3, HeyReach 3, Smartlead 2). Seven
regex hits were dropped because they only read analytics, reply or unsubscribe. The
percentages below are static checks of node settings, so they show what a template ships
with, not what a user changes after import.

| Setting (n8n field) | All 504 | 21 sequencer pushes |
|---|---|---|
| HTTP Request `options.batching` on a vendor call | 3 (1 %) | **0** |
| `retryOnFail` on any node | 59 (12 %) | 8; on the push node itself: 1 |
| `continueOnFail` / `onError` continue on a vendor node | 83 (16 %) | 7 |
| `settings.errorWorkflow` or an Error Trigger | 10 (2 %) | 1 |
| None of retry / continue / error workflow on the vendor nodes | — | **13 of 21** |
| Any dedupe guard: vendor skip flag, lemlist `deduplicate`, Remove Duplicates node, Data Table | — | 11 of 21 |
| Remove Duplicates "seen in previous executions" (`removeItemsSeenInPreviousExecutions`) | 14 (3 %) | 3, all from one author's three HeyReach templates |
| Loop Over Items (`splitInBatches`) / Wait | 134 / 86 | 9 / 4 |
| Webhook trigger with `authentication: none` | **120 of 128 webhook nodes** | 12 of 13 |
| LLM node (OpenAI / LangChain) | 250 (50 %) | 16 |

Details that matter:
- **Retry settings are the defaults.** Of the nodes with Retry On Fail, 115 keep
  3 tries × 1,000 ms, 37 use 3 × 5,000 ms, and only 9 use 5 × 5,000 ms. A 1 s fixed wait does
  not get past a minute window. On a non-idempotent create, a retry also re-sends the whole
  node's items (R9 2026-11-01 note).
- **Pacing is a Wait inside a loop, never Batching.** None of the push templates sets
  Batching. The four that pace use a Wait of 1 minute, or a random 8–20 s
  (`Math.floor(Math.random() * 13) + 8`) per item. No template reads a 429 or `Retry-After`.
- **Dedupe across runs is rare.** Of the 41 Remove Duplicates nodes, 27 only dedupe inside one
  execution (`removeDuplicateInputItems`, v1.1 / v2), and 14 remember earlier executions.
  Scheduled templates (150) are the ones that re-read the same sheet or search every run, yet
  only 13 of them keep a history.
- **Instantly pushes:** 4 of the 13 still call the **v1** endpoint `/api/v1/lead/add`. Instantly
  deprecated API v1 on 2026-01-19 (migration guide, search summary), so these templates may
  stop working at any time. The other 9 call v2 `POST /api/v2/leads` (one lead per call) or
  `/api/v2/leads/add`. **5 of those 9 send no `skip_if_in_*` flag.** The official
  `@instantlyai/sdk` types show that the single-lead `CreateLead` takes
  `skip_if_in_workspace` / `skip_if_in_campaign` / `skip_if_in_list` too, so a re-run of
  such a template can add the same person again. The SDK does not say whether a flag left out
  defaults to false.
- **Same flag name, different meaning (SDK doc comments):**
  - On bulk `/leads/add`, `skip_if_in_campaign` means "already in **any** campaign in the
    workspace", and `skip_if_in_workspace` overrides the other flags.
  - On single `CreateLead`, the same flag is described as "already in the campaign".
  - If one workflow swaps one endpoint for the other, the dedupe scope changes without any
    sign in the workflow.
- **The bulk response is enough to reconcile a push,** but no template reads it. `/leads/add`
  returns these counters: `total_sent`, `leads_uploaded`, `in_blocklist`, `duplicated_leads`
  (already in this campaign / list), `skipped_count` (by the `skip_if_*` flags),
  `invalid_email_count`, `incomplete_count`, `duplicate_email_count` (repeated inside the
  payload) and `remaining_in_plan`. It also returns `created_leads[]` with `index` → `id`, so
  each input row maps to the lead it created.
- **The cleanest pushes in the set** are the three HeyReach templates by one author (17034,
  17102, 17193): Remove Duplicates with history, then Retry On Fail, then an error output.
  The Instantly template 18545 (GetProspect + DeepSeek) is the only one that sets all three
  skip flags, `verify_leads_on_import`, retries and continue-on-fail.
- **Cross-check (older collection, 2026-06):** 78 outbound workflows (mostly HubSpot / Pipedrive
  / Clearbit / lemlist). 64 of them have no retry, no continue and no error workflow, and none
  has a Remove Duplicates node. The newer gallery is better on error outputs, but the gaps are
  the same.

## Apply
- **Before you import an n8n.io outbound template, change four things:**
  1. Set Header Auth on every Webhook trigger.
  2. Point the workflow's Error Workflow setting at your alert flow.
  3. Add history dedupe (Remove Duplicates → "seen in previous executions", keyed on email /
     LinkedIn URL) before the sequencer node.
  4. Turn Retry On Fail **off** on create / add-lead nodes. Use retries only on reads.

  The gallery template is a demo, not a production flow: 120 of 128 webhook triggers in it
  have no auth.
- **Instantly pushes from n8n / Clay HTTP:**
  - Replace any `/api/v1/lead/add` call now.
  - Send `skip_if_in_workspace: true` (or `skip_if_in_campaign`, chosen on purpose) on every
    call. Prefer the bulk `/api/v2/leads/add` (≤ 1,000 leads per call).
  - Write its counters (`leads_uploaded`, `duplicated_leads`, `skipped_count`,
    `in_blocklist`, `invalid_email_count`, `remaining_in_plan`) to your ops sheet per batch.
  - Alert when `leads_uploaded + skipped_count + duplicated_leads + in_blocklist + invalid`
    ≠ `total_sent`, or when `remaining_in_plan` gets low.
- **Pace by Batching on the HTTP node, not a random Wait,** sized from the vendor's account
  limit divided by the workflows that share it (R9 2026-11-22). A random 8–20 s Wait per item
  makes a 500-lead push take about 2 hours inside one execution, and it never reacts to a 429.

## Lab impact
- The lab's own n8n workflows have the same gap. 9 Webhook triggers in projects 01–08
  (`icp-scoring-webhook`, `capacity-before-schedule`, `preflight-before-send`,
  `prioritise-before-research`, `enrich-and-route`, `push-and-reconcile`, `intake-and-route`
  ×2, `write-and-route`) have `authentication: none`, and only 07's "reply text filled" uses
  Header Auth. Workflows 01–08 also set no `errorWorkflow`. Only the 09 and 10 workflows do, apart from the alert flow itself.
  New root ROADMAP 09 item: a `check_repo.py` rule that every Webhook trigger has auth and
  every workflow names an error workflow, plus the fix to those workflows.
- 06's `InstantlyAdapter` already uses bulk `/leads/add` with the skip flags. Mapping the
  bulk response counters into the push report is added to the 06 follow-ups in `next_steps`.
- Answers the R9 open question on published templates. The "confirm on a live n8n" questions
  stay open.

## Sources
- https://github.com/scrapernode/awesome-n8n-templates — opened 2026-12-06 (git clone at `e4ba8fa`, 2026-10-24; 2,217 `workflow.json` in lead-generation / lead-nurturing / crm read; third-party mirror of the n8n.io gallery)
- https://github.com/Zie619/n8n-workflows — opened 2026-12-06 (git clone at `94007c1`, 2026-06-24; 2,061 workflow JSON files read; third-party collection)
- https://registry.npmjs.org/@instantlyai/sdk/-/sdk-1.0.0-beta.1.tgz — opened 2026-12-06 (this run read `dist/models/index.d.ts`: `CreateLead` skip flags, `BulkAddLeadsRequest`, `BulkAddLeads200Response` counters; the package was first cited for webhooks in R4 2026-11-29)
- https://developer.instantly.ai/guides/api-v1-migration — search summary, not opened (proxy 403): v1 deprecated 2026-01-19, `lead/add` → `POST /api/v2/leads`
- https://developer.instantly.ai/api-reference/lead/create-lead, https://developer.instantly.ai/api-reference/lead/add-leads-in-bulk-to-a-campaign-or-list — search summary, not opened (proxy 403)
- https://api.n8n.io/api/templates/search — not opened (ENOTFOUND)
