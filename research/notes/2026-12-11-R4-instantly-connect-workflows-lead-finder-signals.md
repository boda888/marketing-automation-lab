# R4 · Instantly's native automation: Connect workflows, Lead Finder agent, SuperSearch signals (2026-12-11)

## Question
The official Instantly CLI moved from 0.2.7 (read 2026-11-16) to 0.3.0 (published 2026-12-09).
What did Instantly add that overlaps the n8n / Clay glue practitioners build around it, how does
it work at the API level, and where does it still fail in ways the owner has to guard against?
Side question from the R4 backlog: does any Smartlead integration package show how the webhook
signature is checked?

## Findings
Everything below comes from the `@instantlyai/cli` 0.3.0 tarball (MIT, published by Instantly's
GitLab CI): `skills/instantly-workflows/` (SKILL.md, references, `assets/examples.json`),
`dist/mcp.js` and `README.md`, compared file by file against 0.2.7. Nothing was run against a
live workspace; no Instantly web page could be opened (network policy, see Sources).

**1. Instantly Connect: an n8n-style workflow engine inside Instantly** (new in 0.3.0).
- API under `/api/v2/automation/…`: `authoring/integrations | triggers | actions | node-schema |
  control-nodes | connections | resources | validate`, `workflows` (+ `/{id}`), `workflows/{id}/test`,
  `workflows/{id}/test-runs/{run_id}`, `workflows/{id}/triggers/{node}/webhook-url`,
  `workflow-templates`, `workflow-template-categories`.
- A workflow is a JSON / YAML document (`version: 1`) of nodes (trigger, action, control) and
  edges. Control nodes: Condition (AND within a group, OR across groups), Switch (first match
  wins), Loop (bounded, `maxIterations`), While / Do (bounded), Merge / Join (does **not**
  concatenate arrays), Delay (≤ 30 days), **Approval** (Slack message with approved / rejected
  edges; without a timeout it waits forever). Tokens: `{{nodeId__field.path}}`.
- Connected apps run through workspace "connections" (OAuth done in the Instantly UI). The
  examples use HubSpot (Find / Create / Update Contact) and Slack (Send Message); triggers include
  "Any Positive Custom Label", a manual Webhook, and website-visitor "person_resolution".
- Saving is optimistic-locked: push carries `revision`; activation needs
  `--expected-revision <timestamp_updated>`; a stale save returns **409** ("pull and merge,
  never retry a stale overwrite"). `workflow_pause` stops future runs, in-flight runs continue.
- Tests are **real runs**: "Tests execute real provider actions and spend credits", ≤ 10 new
  test runs per minute per workspace, a caller-chosen UUID `run_id` reused on transport retries,
  run handles expire 24 h after their last status update. A branch not taken in a test "has not
  been tested".
- Instantly's own caveats in the shipped examples:
  - **HubSpot "Create Contact" deliberately omits email** (internal ticket INS-8059), so the
    positive-reply → HubSpot example "is not a repeat-safe email upsert": a second event for the
    same new person creates a duplicate contact.
  - The positive-reply trigger fires on a label already applied; it does not classify replies.
  - "Meeting booked → stop sequence" sets interest status 2 (meeting booked) scoped by
    `campaign_id`; "Remove Lead from Subsequence" is *not* a stop (it returns the lead to the
    parent campaign).
  - "Identified visitor → outbound" adds the visitor to a campaign; "adding a lead to an
    already-active campaign can send email".
- The manual Webhook trigger is configured by `webhookId` + `httpMethodFilter`; the setup URL
  is "stable", "does not rotate", and should be kept private. No shared-secret, header or
  signature option appears anywhere in the trigger schema or skill — the URL is the credential.
- The MCP side discovers, validates, reads runs and pauses; saving, testing and activating are
  CLI-only commands the user approves. `workflow_activate`, `workflow_run_test`,
  `reply_to_email`, `email_forward` and the lifecycle send-preview tools are tagged as
  open-world (they reach systems outside the workspace).

**2. AI Lead Finder Agent** (`/api/v2/ai-agents/lead-finder`, new): a saved SuperSearch bound to
one campaign that "keeps a campaign stocked", topping it up with newly found + enriched leads
whenever active leads drop below `min_active_leads` (10–10,000). `on_exhaustion`: `pause`,
`fallback` (to `fallback_search_filters`) or `broaden` (filters widened automatically; CLI only,
the MCP schema leaves it out). Top-ups spend credits like a normal enrichment. Over MCP the
create / update tools only return a link — the CLI comment says so because "the agent keeps
adding leads that are emailed once the campaign is sending". The `skip_owned_leads` option was
removed from create / update ("400 body must NOT have additional properties", contract audit
2026-09-19), so the agent schema has no owned-lead skip of its own.

**3. SuperSearch filters gained buying signals and owned-lead skips.**
- `signals`: 25 keys "(Autobound)": `job_change`, `promotion`, LinkedIn / X / YouTube posts,
  `traffic_surge` / `traffic_decline`, Glassdoor ±, four Reddit kinds (buying intent, pain point,
  churn risk, competitor mention) and eight website kinds (product launch, pricing change,
  expansion, executive change, funding, partnership, compliance, technology adoption). Each is a
  key or `{key, period_days 30–90 (default 90), keywords}`; leads matching **any** listed signal
  are returned. `/supersearch-enrichment/signal-keywords-facet` lists the top keyword tokens of
  the last 90 days per category (e.g. new job titles).
- The filter returns leads, not dated evidence: no field in the schema carries the signal's URL
  or date back to the caller.
- `skip_owned_leads` and `show_one_lead_per_company` are read only as top-level fields on count /
  preview; the CLI moves a copy found inside `search_filters` because the endpoint ignores it
  there.
- Unknown filter keys are refused client-side because "the API would otherwise ignore it and
  return the UNFILTERED result set"; a location the API cannot resolve "is silently dropped and
  the search runs worldwide"; seniority values `C-Level`, `VP-Level` etc. "are accepted but match
  zero leads".
- Enrichment import (`/supersearch-enrichment/enrich-leads-from-supersearch`) takes
  `custom_flow`, an ordered provider waterfall such as `["instantly","findymail","leadmagic"]`,
  and turns verification on automatically. New `integrations_run` runs one provider lookup
  (e.g. BuiltWith technologies for a domain) and charges Instantly credits only when data is found.

**4. Lifecycle** (`/api/v2/lifecycle/…`, new): broadcasts, journeys, contacts, segments, tags,
templates, sending domains, conversions and `events/track` — marketing email to opted-in
contacts. `events_track` "can enrol the contact in an active journey that sends real email".

**5. Smartlead webhook signing (side question).** None of the four Smartlead packages read today
verifies a signature: `@jzakirov/smartlead` 0.3.2 compares a configured secret with the payload
`secret_key` or an `Authorization` / `x-smartlead-secret` / `x-webhook-secret` header;
`@automateitplease/n8n-nodes-smartlead` 1.0.4, `smartleadai-mcp` 0.2.0 and
`@mambalabsdev/mcp-sequencer-event-poller` 1.0.3 have no signature check in code. The Standard
Webhooks HMAC (`webhook-id` / `webhook-timestamp` / `webhook-signature`) and the JWT option stay
search-summary-only.

## Apply
- **HubSpot from Instantly Connect:** do not use the native "Create Contact" for reply → CRM
  until it carries email. Route positive replies to your own upsert (n8n HubSpot node / batch
  upsert by email) or add a Find-by-email → Condition guard *and* accept that two events in a
  row can still create two contacts. Count HubSpot contacts without email weekly.
- **Webhook triggers in Connect:** treat the setup URL as a secret (no header or signature
  option exists); only the booking tool should know it, and the payload must carry `campaign_id`
  so the stop is scoped. Use "Update interest status = meeting booked", never "remove from
  subsequence", to stop a sequence.
- **Lead Finder agents:** before switching one on, put your global suppression into Instantly's
  blocklist and set `on_exhaustion: pause` (not `broaden`) — `broaden` changes the ICP without a
  human, and the agent has no owned-lead skip option of its own. Watch credits per top-up.
- **SuperSearch signals as a filter, not as a hook:** a `job_change` or `website_funding` match
  is a reason to prioritise, not a line to write — you get no source URL or date back. Re-find
  the evidence (press page, careers page) before a personalised first line. Always run
  `enrichment count` / preview first: one misspelt key or an unresolved location returns the
  whole database.
- **Testing a Connect flow** runs real actions: use a test campaign and a test HubSpot record,
  test every branch, and keep the same `run_id` when you retry a timed-out test.

## Lab impact
- 06 sequencer sync: a vendor-side Lead Finder agent can add leads to a campaign behind the lab's
  push log; `/v1/reconcile` should report campaign members the lab never pushed (and members
  that are on the lab's suppression list) as their own outcome. Added to next_steps.
- 08 CRM sync: the lab's upsert-by-email stays the CRM path; Instantly's own HubSpot create is a
  documented duplicate source, worth a fixture (same new person, two positive-label events).
- 03 signals: vendor signal filters (Instantly / Autobound) are an input of `Unknown` evidence
  quality — a lead found by a signal filter carries the filter key + window as provenance, never
  an `EventDate` or evidence URL; no personalisation line from it. Added to next_steps.

## Sources
- https://registry.npmjs.org/@instantlyai/cli/-/cli-0.3.0.tgz — opened 2026-12-11 (README.md,
  INSTANTLY.md, skills/instantly-workflows/SKILL.md, references/authoring.md,
  references/patterns.md, assets/examples.json, dist/mcp.js, package.json)
- https://registry.npmjs.org/@instantlyai/cli/0.2.7 — opened 2026-12-11 (tarball, for the diff)
- https://registry.npmjs.org/@jzakirov/smartlead/-/smartlead-0.3.2.tgz — opened 2026-12-11 (index.ts, README.md)
- https://registry.npmjs.org/@automateitplease/n8n-nodes-smartlead/-/n8n-nodes-smartlead-1.0.4.tgz — opened 2026-12-11
- https://registry.npmjs.org/smartleadai-mcp/-/smartleadai-mcp-0.2.0.tgz — opened 2026-12-11
- https://registry.npmjs.org/@mambalabsdev/mcp-sequencer-event-poller/-/mcp-sequencer-event-poller-1.0.3.tgz — opened 2026-12-11
- https://registry.npmjs.org/-/v1/search (queries: smartlead, lemlist mcp, standardwebhooks, instantly warmup) — opened 2026-12-11
- https://helpcenter.smartlead.ai/en/articles/470-secure-your-smartlead-webhooks-with-signing-hmac — search summary, not opened (Standard Webhooks HMAC-SHA256, raw body; JWT as article 481)
- Not reachable 2026-12-11: api.smartlead.ai, helpcenter.smartlead.ai (ENOTFOUND); www.smartlead.ai,
  instantly.ai, developer.instantly.ai, www.zapmail.ai, www.mailforge.ai, docs.lemlist.com,
  developer.lemlist.com, app.lemlist.com (network policy 403). No prices for Connect, Lead Finder
  or signals were seen.
