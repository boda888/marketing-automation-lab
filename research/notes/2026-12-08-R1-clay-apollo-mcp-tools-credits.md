# R1 · Clay's hosted MCP tools and Apollo MCP credits per call (2026-12-08)

## Question
1. Does Clay.com ship a first-party MCP server, and which tools does it give an agent?
   (Open since 2026-10-22; earlier runs only had search summaries.)
2. What does each Apollo MCP tool call cost in credits, and do MCP calls count against the
   API rate limits?

## Findings
Method: Clay and Apollo hosts were blocked again this run (`developers.clay.com`,
`university.clay.com`, `docs.apollo.io` DNS-blocked; `mcp.apollo.io` and `api.clay.com`
refused by the proxy), so nothing was called live. Opened instead: the official MCP Registry
API, the npm registry entries and tarballs listed below. Facts from a third-party package
are marked as such.

**Clay.com has a first-party hosted MCP server — but not in the MCP Registry.**
- Endpoint `https://api.clay.com/v3/mcp`, sign-in by OAuth (no API key to paste), one
  connection = one person's Clay account = one workspace; it spends that workspace's credits.
  Source: `@meetopenbot/clay` 0.1.0 (third-party agent built on it, npm, 2026-11-09), which
  hard-codes that URL; a search summary of Clay's developer docs adds a **local** variant:
  `clay mcp` over stdio from the Clay CLI, auth from `clay login` or `CLAY_API_KEY`,
  pinned to the workspace the credential was scoped to at start-up (not opened).
- Registry search for "clay" (2026-12-08): ~20 servers, none from Clay.com; the name
  `clay-mcp` / `@clayhq/clay-mcp` 1.0.4 belongs to **clay.earth** (personal CRM; README
  links `web.clay.earth`). Pick the Clay.com connector by URL, not by name.
- **Tool list** (the third-party package says "Clay's MCP server lists 18 tools to every
  token"; it allow-lists 16 and names the other two):

  | Group | Tools | Effect |
  |---|---|---|
  | workspace | `get-current-workspace`, `get-credits-available` | read |
  | public search | `search-companies`, `search-contacts`, `search-contacts-by-name`, `load-more-search-results` (by `taskId`), `get-task-context` | read (base fields only) |
  | enrichment | `add-company-data-points`, `add-contact-data-points` | **spends credits** per company / person, async |
  | Clay functions | `list_subroutines`, `get_subroutine_input_options` (read); `run_subroutine` (on search results), `run_subroutine_no_mapping`, `run_subroutine_direct` (on given values, one run per input set) | **spends credits** |
  | own data (Clay Audiences) | `query-objects`, `ask-question-about-accounts` | read |
  | left out | `track-event` (analytics to Clay), `get-task` (Clay's private widget tool) | — |

  No tool deletes anything; none edits tables, workflows or CRM records or sends email.
- **Async enrichment:** enrichment and functions return before values exist; the agent polls
  `get-task-context` until values are complete, and should read it **before** enriching to
  see whether a value was already bought. Enrichment takes `entityIds`, so a subset of a
  search can be enriched. The package's own guard: ask before enriching or running a
  function on more than 10 records.
- Not settled (search summaries only, sources disagree): whether search spends credits
  ("free" vs "same as in a table"), result caps per query (≤ 100 in one review), 7 vs 17 vs
  18 tools, and a "500 bonus credits to test" offer.

**Apollo MCP — credits per call and limits.**
- Registry: `io.github.apolloio/apollo-mcp` 0.1.2 published 2026-12-02 (description now
  "…load outreach sequences, and query sales analytics", website `docs.apollo.io/docs/apollo-mcp`),
  remote `https://mcp.apollo.io/mcp`; npm `@apolloio/mcp` still 0.1.1 (2026-07-01). The tool
  list in the plugin's skills is unchanged from the 2026-10-22 note (12 tools named).
- From Apollo's own skill files (`@apolloio/mcp` 0.1.1): `apollo_people_match` = "consumes
  1 Apollo credit"; `apollo_people_bulk_match` = up to **10 people per call**, credits per
  person ("tell the user exactly how many credits"); `sequence-load` quotes "[N] credits for
  enrichment" for N contacts. `/apollo:prospect` calls `apollo_organizations_bulk_enrich` on
  the top 10 companies **without** a credit warning — whether org enrichment is charged is
  not stated anywhere opened.
- Search summaries (Apollo docs, not opened): `mixed_people/api_search` uses **0 credits**;
  bulk match charges only when data is returned, and a low `match_confidence` match is
  charged only if it returns data you did not send; `reveal_personal_emails` /
  `reveal_phone_number` are off by default and "potentially consume credits"; MCP calls are
  bounded by the plan's credits and **count against the plan's API rate limits** (separate
  limits for enrichment vs other endpoints, fixed windows), plus a per-IP cap on the MCP
  server shared by clients behind one IP; adding / removing sequence contacts costs no credits.
- Order problem in Apollo's `sequence-load` skill: it enriches (`bulk_match`, credits) **then**
  creates contacts with `run_dedupe: true`, so a person already in the Apollo CRM is paid for
  before dedupe catches them; enrolment sends `sequence_active_in_other_campaigns: false`.

**Clay vs Apollo over MCP, side by side**

| | Clay (`api.clay.com/v3/mcp`) | Apollo (`mcp.apollo.io/mcp`) |
|---|---|---|
| auth / scope | OAuth, one workspace per connection | OAuth, user's permissions |
| search | async task + `load-more-search-results` | sync, `per_page` |
| enrichment | async, poll `get-task-context`, subset by `entityIds` | sync, ≤ 10 per bulk call |
| already bought? | `get-task-context` shows existing values | none; `run_dedupe` only at contact create |
| can start outbound | no (no send / table / CRM writes) | yes (`emailer_campaigns_add_contact_ids`) |
| credit balance tool | `get-credits-available` | none in the skills (REST `usage_stats`, 0 credits) |

## Apply
- Connect the Clay connector whose endpoint is `https://api.clay.com/v3/mcp` (Claude's
  connector directory, OAuth), not a package found by searching "clay mcp" — the npm /
  registry "Clay MCP" is clay.earth.
  Use a **separate workspace** (or a Sales-Rep-style seat) with a small credit pool for
  agent experiments: the connection spends whatever workspace it signed in to.
- In a Clay agent session: search → shortlist → `get-task-context` → enrich only the
  `entityIds` you picked → poll until complete. Never let the agent enrich a whole search;
  check `get-credits-available` before and after the first batch to learn the real cost.
- In Apollo via Claude: search is the free step; dedupe against your CRM / earlier pulls
  **before** `people_bulk_match`, not after (Apollo's own `sequence-load` pays first), and
  set `reveal_personal_emails: false` for B2B lists. Run agent sessions off-peak or with a
  separate key budget: MCP calls eat the same per-team rate limit as your n8n / Clay HTTP
  calls to Apollo.
- Measure once on a trial key: `usage_stats` before / after 10 `organizations_bulk_enrich`
  rows to settle whether org enrichment is charged.

## Lab impact
13 (GTM MCP server): add two behaviours the vendors show — enrichment tools take explicit
ids from a previous read (never "all results") and a free read tool reports what is already
bought before a spend; slow enrichments return a task id + status tool (already in the item).
09 `RateBudget` already scopes Apollo per team, which is the right unit: MCP sessions draw
on the same limits, so the budget's own count understates use while an agent is connected
(no code change). Root `ROADMAP.md` item 13 edited.

## Sources
- https://registry.modelcontextprotocol.io/v0/servers?search=clay — opened 2026-12-08
- https://registry.modelcontextprotocol.io/v0/servers?search=apolloio — opened 2026-12-08
- https://registry.modelcontextprotocol.io/v0/servers?search=apollo — opened 2026-12-08
- https://registry.npmjs.org/@meetopenbot%2Fclay (tarball 0.1.0: `dist/index.js`, `README.md`) — opened 2026-12-08 (third-party)
- https://registry.npmjs.org/@clayhq%2Fclay-mcp (README: clay.earth) — opened 2026-12-08
- https://registry.npmjs.org/@apolloio/mcp/-/mcp-0.1.1.tgz (`skills/*/SKILL.md`, `.mcp.json`, `.claude-plugin/plugin.json`) — opened 2026-12-08
- https://developers.clay.com/cli/reference/mcp.md — search summary, not opened (DNS-blocked)
- https://docs.apollo.io/docs/apollo-mcp-server-documentation — search summary, not opened (DNS-blocked)
- https://docs.apollo.io/reference/people-api-search — search summary, not opened
- https://docs.apollo.io/reference/bulk-people-enrichment — search summary, not opened
- https://reply.io/blog/clay-mcp/ and https://www.cleanlist.ai/blog/2026-10-01-clay-mcp-server-review — search summaries, not opened
