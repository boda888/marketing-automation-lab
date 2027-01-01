# R4 · lemlist's official MCP server: tools, launch confirmation, what can send (2027-01-01)

## Question
Open since 2026-10-25: lemlist's CLI config points at a hosted MCP server
(`https://app.lemlist.com/mcp`), but no tool list could be found (not in CLI 0.3.2 / 0.4.0, not in
the MCP registry on 2026-11-05). Which tools does the official server expose, which of them can
start sending or spend credits, and what guard does lemlist itself put in front of them?

## Findings
Method: help.lemlist.com, developer.lemlist.com, docs.scalekit.com and www.lemlist.com were
refused again by the session's network policy (DNS / proxy 403). Two first-party sources were
reachable, and I read both:
- the official MCP registry (`registry.modelcontextprotocol.io`);
- lemlist's own plugin repository `l3mpire/lemlist-plugin` (MIT). I read it as a tarball from
  codeload.github.com: README, SECURITY.md, `server.json`, the plugin manifests and the four
  `skills/*/SKILL.md`.

The plugin names the tools its skills call, but it is not a full tool reference. The server's
own reference (help article 15565943) stayed blocked. Nothing was run against the server; it
needs a lemlist sign-in.

**1. The server is now official and listed.**
- The registry entry is `io.github.l3mpire/lemlist`: Streamable HTTP at `https://app.lemlist.com/mcp`.
  Version 1.0.0 was published 2026-11-18 and 1.0.1 (latest) on 2026-11-26.
- It is published from the `l3mpire` GitHub org via GitHub OIDC (`publish-mcp-registry.yml`, no
  stored secret). That is what separates it from the registry's third-party "lemlist" servers,
  for example `io.usefulapi/lemlist` ("read campaigns … and pause campaigns", a separate host).
- Auth is OAuth 2.1 with dynamic client registration + PKCE, and you pick the **team** on the consent screen.
  An API key is the alternative. One connection = one team's campaigns, senders and credits.
- The plugin itself (v1.1.0) holds only manifests and skills; lemlist runs the server. It ships
  manifests for Claude Code, Cursor, Gemini CLI, Grok, Codex, Antigravity and Copilot.

**2. Tools the official skills call, by effect.**
| Effect | Tools |
|---|---|
| read | `get_team_info` (incl. credits left), `get_campaigns`, `get_campaigns_stats` (≤ 100 ids, `startDate` / `endDate`, `channels`), `get_campaigns_reports`, `get_campaign_sequences`, `get_senders`, `get_campaign_senders`, `get_contact_lists`, `get_lemleads_filters`, `list_domains`, `check_domain_health`, `get_statistics` (`type: "lemwarm"`), `run_deliverability_audit` (documented read-only), `validate_campaign_readiness`, `load_skill` (server-side playbooks: `campaign-builder`, `copywriting`, `lead-search`, `senders`, `deliverability-audit`) |
| search (free per the skill) | `lemleads_search` (`mode` companies / people, `searchId` → `fromSearchId` reruns, `filterWarnings`) |
| write, no send | `create_campaign_with_sequence`, `add_sequence_step` (`userConfirmed: true` once the user approved the sequence), `add_leads_to_campaign` (**≤ 100 per call**, per-lead `outcome`: added / already in the campaign / missing identifier), `push_contacts_from_people_database` (≤ 1,000 `profileIds`) |
| spends credits | enrichment options on lead writes: `enrichFeatures` `find_email` / `find_phone`, `findEmail`, `findPhone`, `verifyEmail`, `linkedinEnrichment`, "charged only when a value is found" |
| **sends** | `launch_campaign`, `set_campaign_state` (`action: "start"` resumes a paused campaign), `run_inbox_placement_test` ("sends a real email"), `configure_domain_dns` (changes DNS) |

**3. Launch is a server-side two-step.**
- `launch_campaign` called without `userConfirmed` returns `awaiting_confirmation`. Only a second
  call with `userConfirmed: true` launches.
- The response reports `reviewedCount`, `scannedCount` and `blockedReasons`. `autoReview`
  (future leads send automatically) is a separate choice, "off unless they ask".
- This is the "model-settable confirm flag" pattern: the same model that gets the
  `awaiting_confirmation` answer can send the second call. It guards against a one-shot
  mistake; it does not prove a human said yes. The skill's rule ("never set `userConfirmed: true`
  without a yes from the user in this conversation") is prompt text, not enforcement.
- The skill gives resume as `set_campaign_state` with `action: "start"`. It names no
  confirmation step for resume. The developer `skill.md` (search summary) ends its
  launch workflow with `set_campaign_state`, not `launch_campaign`. So whether every path to
  "sending" sits behind the two-step is **not established**.
- The help article's intro (search summary, not opened) says read requests run immediately and
  write requests ask for confirmation, with starting a campaign listed as a write.

**4. Stats semantics that matter for any report built on them** (from `lemlist-campaign-report`):
- `messageMetrics.sent` / `delivered` and `leadMetrics.reached` match the **Campaign Reports**
  tiles, not the Reports Dashboard, which "counts differently".
- For LinkedIn, `delivered` repeats `sent`, so a LinkedIn delivery rate is meaningless.
- `notDelivered` counts failed attempts **outside** `sent`: failure rate =
  `notDelivered / (sent + notDelivered)`, not `1 − delivered / sent`.
- `steps[]` has one row per A/B variant, and `messageMetrics.perChannel` splits by channel.

**5. Not found.** No lead-level pause / resume tool is named in the official skills. Third-party
wrappers (Pipedream "pause lead from all campaigns", Deepline `lemlist_pause_lead` with optional
`campaign_id`) do expose one, seen in search only. The full tool list, rate limits, and whether the
server checks the team's unsubscribe / blocklist on `add_leads_to_campaign` are also still unknown.

## Apply
- If you connect lemlist to Claude / Cursor, use the **registry entry `io.github.l3mpire/lemlist`**
  (or `claude mcp add --transport http lemlist https://app.lemlist.com/mcp`), not a third-party
  "lemlist MCP" that would hold your API key on someone else's host. Consent with a test team
  first if the client auto-approves tools.
- In the client, block or require manual approval for `launch_campaign`, `set_campaign_state`,
  `run_inbox_placement_test` and `configure_domain_dns`. The two-step `userConfirmed` is a speed bump,
  not an approval, and resume has no documented confirm.
- Let an agent build drafts (create campaign, add steps, add ≤ 100 leads per call,
  `validate_campaign_readiness`) and do the launch yourself in the UI. Keep `autoReview` off, so new
  leads an n8n flow pushes later still wait for review.
- Before any enrichment option on an agent lead write, read credits with `get_team_info` and
  cap it: cost = per-lead price × leads. Searching `lemleads_search` alone spends nothing.
- In lemlist numbers: compute bounce / failure as `notDelivered / (sent + notDelivered)`, never
  quote a LinkedIn "delivery rate", and compare against Campaign Reports, not the Dashboard.

## Lab impact
- Confirms the design already in ROADMAP 13 (GTM MCP server): a confirm flag the model can set
  is not an approval. lemlist's own server uses exactly that pattern, so the lab's plan-id +
  out-of-band approval stays the differentiator. No new root ROADMAP item is needed.
- 14-calls-ai-voice holds: an agent calling `set_campaign_state start` restarts a paused campaign.
  Whether lead-level pauses (our holds) survive a campaign resume is unknown. Added as a new
  R4 question; until it is answered, the hold reconcile's report mode is the check after any resume.
- 10-reporting: if vendor stats are ever cross-checked against the event log, use the failure
  formula above and drop LinkedIn delivery rate.

## Sources
- https://registry.modelcontextprotocol.io/v0/servers?search=lemlist — opened 2027-01-01
- https://codeload.github.com/l3mpire/lemlist-plugin/tar.gz/HEAD (README.md, SECURITY.md, server.json, .claude-plugin/plugin.json, ai-catalog.json, .github/workflows/publish-mcp-registry.yml, skills/lemlist-launch-campaign, lemlist-find-leads, lemlist-campaign-report, lemlist-deliverability-check SKILL.md) — opened 2027-01-01
- https://help.lemlist.com/en/articles/15565943-lemlist-mcp-full-tools-reference — search summary, not opened (ENOTFOUND)
- https://developer.lemlist.com/skill.md — search summary, not opened
- https://docs.scalekit.com/agentkit/connectors/lemlistmcp/ — search summary, not opened (ENOTFOUND; third-party connector, "202 tools")
- https://pipedream.com/apps/lemlist/actions/pause-lead-from-all-campaigns — search summary, not opened
- https://deepline.com/docs/providers/lemlist/lemlist-pause-lead.md — search summary, not opened
