# R8 · Agent-run vs n8n-run: who calls the MCP tool, and what happens on a timeout (2026-12-05)

## Question
Open R8 item "agent-run workflows vs n8n: when each is the right tool". Concretely: with the
GTM tools now reachable over MCP (HubSpot, Clay, Apollo, HeyReach…), what changes when the
caller is (a) Claude through the API's MCP connector, (b) an n8n AI Agent, (c) n8n calling
an MCP tool **without** a model, or (d) an agent calling an n8n workflow exposed as an MCP
server? Side check on the two other open R8 items (HubSpot remote server, Clay connector):
vendor doc hosts are still unreachable from this environment, so only registry / npm facts
and search summaries are new.

## Findings

**1. n8n now has a deterministic MCP call: the *MCP Client* node** (`@n8n/n8n-nodes-langchain`
3.4.3 on npm, published 2026-12-04, `dist/nodes/mcp/McpClient/McpClient.node.js` read, not run).
- A normal Main-in / Main-out node ("Standalone MCP Client"), not an AI-tool sub-node: you
  pick **one tool** from the server's list and map its arguments per item (manual fields or
  a JSON object). No model decides whether, how often or with what arguments it runs.
- Auth: Bearer, Header, Multiple Headers, generic OAuth2 or *MCP OAuth2*; transport defaults
  to Streamable HTTP. Items are called **one after another** over one connection; option
  `timeout` defaults to **60,000 ms** per call.
- **Version trap:** only `typeVersion >= 1.1` (the default for new nodes) turns a tool result
  with `isError: true` into a node error (with *Continue On Fail* it becomes an error item).
  A v1 node passes the error result on as ordinary output data. The AI-tool variant has the
  same split at `typeVersion >= 1.3` (`shared/runtime.js`). Old workflows keep their version.
- The SDK client is still built with `capabilities: {}` (`shared/utils.js`), so a server's
  elicitation-based "confirm this write" never reaches a human here either (as found for the
  agent node on 2026-11-11).

**2. n8n as the MCP server (*MCP Server Trigger*): queue mode turns slow tools into a
120 s error, without stopping the work** (same package, `McpTrigger/McpServer.js`,
`execution/*.js`).
- Regular mode (`DirectExecutionStrategy`) awaits `tool.invoke(args)` with **no timeout** of
  its own.
- Queue mode (`QueuedExecutionStrategy`) hands the call to a worker and waits on a pending
  promise keyed `<sessionId>_<requestId>`; after **120,000 ms** it rejects with
  `Worker tool execution timeout`, which the server returns to the agent as an error tool
  result. Nothing in these files cancels the worker's execution, so the write may still land
  after the agent was told it failed — an agent that "retries on error" then writes twice.
- When a session is cleaned up, pending calls are **resolved with `undefined`**, not rejected
  (`PendingCallsManager.cleanupBySessionId`).
- A `tools/call` without an `arguments` object is refused (`Require a name and arguments`).

**3. Claude's API-side MCP connector: tools only, allow-lists, and a pinned tool list**
(platform.claude.com MCP connector page, opened 2026-12-05).
- Beta header `mcp-client-2025-11-20` (the 2025-04-04 version is deprecated); not ZDR-eligible.
  Only **tool calls** from the MCP spec are supported — no elicitation, so no server-side
  confirmation form; the page's own advice is to **denylist write / destructive tools** when a
  human confirmation step is wanted.
- Servers must be public HTTP (Streamable HTTP or SSE); local stdio servers cannot be used.
- Per-tool control lives in an `mcp_toolset`: `default_config.enabled: false` + `configs`
  that enable named tools = allow-list. An unknown tool name in `configs` only logs a backend
  warning — no error, so a typo silently leaves a tool disabled (or, in a denylist, enabled).
- New beta `mcp-client-2026-09-15`: responses carry an `mcp_tool_listing` block with the
  tools the server returned, and an `mcp_toolset.tools` field **pins** that list, so a vendor
  adding or changing tools mid-conversation does not change what the model sees. Results come
  back as `mcp_tool_result` blocks with `is_error`.
- In Managed Agents, MCP servers are declared on the agent and credentials come from a vault
  per session (page summary line; Managed Agents pages not opened).

**4. Vendor servers — what is (still) not confirmed.**
- MCP registry (2026-12-05): no `com.hubspot*` or Clay.com entry; searches for `hubspot` /
  `clay` return only third-party servers. `@hubspot/mcp-server` on npm is still 0.4.0.
- HubSpot remote server (search summary, developers.hubspot.com ENOTFOUND): GA 2026-04-13;
  CRM writes go through one tool, `manage_crm_objects`, which the docs say asks for explicit
  user confirmation before every create / update; a third-party test reports the tool count
  changed during testing. Unverified — and per finding 3, a client without elicitation would
  not show that confirmation at all (how HubSpot falls back is unknown).
- Clay.com connector (search summary, university.clay.com ENOTFOUND): runs from an agent use
  the same Actions / Data credits as in a table, no MCP surcharge or separate allowance;
  people / company search is free; one third-party review says ≤ 100 results per query;
  a "Sales Rep" role gets MCP-only access with no tables. No per-call credit cap found.

**5. Put together — when each is the right tool.**

| Job | Better run by | Why (from the findings) |
|---|---|---|
| Fixed steps on every row (enrich → verify → score → push) | n8n, MCP Client node or HTTP | no model choosing calls; per-item errors, retries, dedupe keys stay in your loop; 60 s timeout per call |
| One-off research, list building, "find me 20 accounts like X" | agent (Claude + connector) | open-ended search; reads cost nothing in Clay search; allow-list read tools only |
| Writes to CRM / sequencer / credits spend from an agent | agent proposes, n8n executes | neither n8n's client nor the API connector shows elicitation; a confirm flag becomes model-settable |
| Agent needs your pipeline as tools | n8n MCP Server Trigger, fast idempotent tools only | queue mode errors at 120 s while the worker keeps going; long jobs should return a job id |

## Apply
- **Per-row steps in n8n:** call vendor MCP tools with the new **MCP Client** node (or plain
  HTTP), not an AI Agent — check the node is **v1.1** (open the node, Settings / version), or
  error results flow on as data and your IF node sees "success".
- **Exposing n8n workflows to Claude** (MCP Server Trigger in queue mode): keep every tool
  under ~2 minutes and idempotent (dedupe key on the lead), and for anything slower return a
  `job_id` at once and give the agent a second "get status" tool. Tell the agent in the tool
  description not to retry a write after a timeout without checking status.
- **Claude API / Managed Agents with HubSpot or Clay connectors:** allow-list read tools
  (`default_config.enabled: false`), leave `manage_crm_objects` / credit-spending Functions
  disabled, and pin the tool list with `mcp-client-2026-09-15` so a vendor release cannot add
  a write tool mid-run. Double-check tool names — a typo is only a backend warning.
- Measure: n8n MCP-Trigger executions that finished after the caller saw
  `Worker tool execution timeout` (compare execution end time with the error time), and
  agent-originated CRM writes with no approval row (target 0).

## Lab impact
Project 13 (GTM MCP server): `outbound` / `spends_credits` tools must be idempotent on a
caller-supplied key (an agent retrying after a client-side timeout must not write twice), and
any tool that can take longer than the slowest known client timeout (n8n queue mode 120 s,
MCP Client node 60 s) returns a job id plus a status tool instead of blocking. ROADMAP 13 item
edited (no new item).

## Sources
- https://registry.npmjs.org/@n8n/n8n-nodes-langchain/-/n8n-nodes-langchain-3.4.3.tgz — downloaded and read 2026-12-05 (`dist/nodes/mcp/McpClient/McpClient.node.js`, `McpClientTool/McpClientTool.node.js`, `shared/runtime.js`, `shared/utils.js`, `McpTrigger/McpServer.js`, `McpTrigger/execution/{Direct,Queued}ExecutionStrategy.js`, `PendingCallsManager.js`), not executed
- https://platform.claude.com/docs/en/agents-and-tools/mcp-connector — opened 2026-12-05
- https://registry.modelcontextprotocol.io/v0/servers?search=hubspot (also `clay`, `com.hubspot`, `com.clay`) — opened 2026-12-05
- https://registry.npmjs.org/@hubspot/mcp-server — opened 2026-12-05 (latest 0.4.0)
- https://developers.hubspot.com/docs/apps/developer-platform/build-apps/remote-mcp-server-tools — search summary, not opened (ENOTFOUND)
- https://developers.hubspot.com/changelog/remote-hubspot-mcp-server-is-now-generally-available — search summary, not opened (ENOTFOUND)
- https://tldv.io/ru/blog/hubspot-mcp/ — search summary, not opened
- https://university.clay.com/docs/mcp-settings and https://university.clay.com/docs/mcp-troubleshooting-and-faqs — search summaries, not opened (ENOTFOUND)
- https://reply.io/blog/clay-mcp/ — search summary, not opened
