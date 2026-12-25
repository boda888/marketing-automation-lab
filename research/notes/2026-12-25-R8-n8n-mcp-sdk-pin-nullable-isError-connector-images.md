# R8 · n8n MCP nodes still on SDK 1.32.0; nullable params, refusals and `isError` across n8n 2.x / 3.x; Claude connector `mcp-client-2026-11-21` (2026-12-25)

## Question
Open item from `research/ROADMAP.md` R8: have n8n's MCP nodes moved past
`@modelcontextprotocol/sdk` 1.32.x, and do they now declare Tasks or elicitation for the
stateless 2026-07-28 revision? Does the Claude API MCP connector add Tasks or input requests?
Side question from the 2026-12-24 run (findings read but not written up then): what changed
in n8n 3.x's MCP nodes that a GTM MCP server (ROADMAP 13) has to design around — nullable tool
parameters, refused calls, and tool errors reported back to the agent.

Everything below is read from published npm tarballs and the connector docs page, not run.

## Findings

**1. Nobody moved: SDK 1.32.3, protocol 2025-11-25, n8n pinned to 1.32.0 (2026-12-25).**

| Package | dist-tags (2026-12-25) | SDK pin | Client capabilities |
|---|---|---|---|
| `@modelcontextprotocol/sdk` | latest 1.32.3 (2026-12-17) | — | `LATEST_PROTOCOL_VERSION = '2025-11-25'` in `dist/cjs/types.js` |
| `@n8n/n8n-nodes-langchain` | latest / stable 3.7.5, beta 3.8.1, release-v2 2.50.19 (2026-12-23/24) | `1.32.0` in all three | `new Client(..., { capabilities: {} })` in `nodes/mcp/shared/utils.js` (all three) |
| `n8n` (npm) | latest 2.50.20 (2026-12-24) | bundles nodes-langchain 2.50.19 | same |

So n8n as an MCP **client** still declares no elicitation and no tasks extension, and is not
on the stateless 2026-07-28 revision — the 2026-12-15 note's conclusion (job handle as a plain
tool result + status tool; native Tasks only `optional`) still holds.

**2. Server side: n8n's MCP Server Trigger uses elicitation only to connect credentials.**
All three versions have `handleCredentialGate`: when a tool's credentials are not configured
for the calling user and the client declared `elicitation.url`, the server sends one URL-mode
elicitation per missing credential (timeout 300 s) and answers with text ("A connection page
was opened … retry the request"); otherwise it returns an `isError` result listing the
credentials. It never elicits to confirm a write — confirmation for outbound / credit-spending
tools still has to live in the server's own logic (ROADMAP 13 plan id + external approval).

**3. 3.x only: per-call execution admission → refusal as an `isError` tool result.**
In 3.7.5 / 3.8.1 the Server Trigger calls `context.checkExecutionAdmission()` for every
`tools/call`. When it is not allowed, nothing is enqueued and the client gets
`formatToolResult(admission.message, true)` — an ordinary tool result with `isError: true`
and the admission message as text (in SSE queue mode relayed through a `mcpRefusalRelay`
marker). What `checkExecutionAdmission` checks (concurrency, quota, plan) is in n8n core, not
in the package — not read. For an agent this means a refused call looks exactly like a tool
failure unless the text says otherwise.

**4. 3.x only: a sub-tool's `isError` survives the Server Trigger; on 2.x it is lost.**
`MessageFormatter.formatToolResult` in 3.7.5 / 3.8.1 parses a string result from an MCP tool
as either a content array or `{ isError: true, content: [...] }` and keeps `isError`. 2.50.19
only recognises a bare content array, so an n8n workflow that relays another MCP server's
error result returns it to the agent as **successful** text. Same for the agent reading it.

**5. MCP Client node: nullable parameters.** 3.x `withoutNull()` turns `type: [T, "null"]` and
`anyOf` / `oneOf` with one non-null variant into that variant before building the node's
fields, so `enum` and `format: date-time` survive. 2.50.19 has no such step: a property with
`anyOf: [{type: string, enum: [...]}, {type: null}]` has no top-level `type`, maps to a free
`string` field and the enum options are gone (the enum sits on the variant). A union of two
non-null types stays unmapped in both.

**6. Claude API MCP connector (page opened 2026-12-25).**
- Limitations unchanged: "only tool calls are currently supported" — no Tasks, no
  elicitation / input requests.
- New beta header `mcp-client-2026-11-21`: everything `mcp-client-2026-09-15` does (recorded /
  pinnable tool list, `mcp_tool_listing` block) **plus images from tools** in
  `mcp_tool_result`. It cannot be combined with another `mcp-client` header (400). Images are
  always left out when the tool reports an error, and a request that sends an image back under
  another `mcp-client` header gets a 400.
- On Claude Opus 5.6 / Sonnet 5.6 the API validates `mcp_server_name` (also in `mcp_tool_use`
  blocks sent back): empty, too long or unsupported characters (e.g. `localhost:8080`) →
  400 `mcp_server_name_invalid`. Use short ASCII names with `-` / `_`.
- Unknown tool names in `configs` are still accepted (no error for a typo).

## Apply
- If you build an n8n workflow that wraps another MCP server's tool behind an MCP Server
  Trigger and still run **n8n 2.x**, the agent never sees that tool's errors as errors: add an
  IF after the tool that turns `isError` into a node error, or move that workflow to 3.x.
- In n8n 2.x MCP Client nodes against a vendor server whose tools have optional enum
  parameters (HubSpot object types, sequencer status fields): the dropdown is gone, the field
  is free text — type the exact value or use 3.x.
- Claude API connector with HubSpot / Clay / Apollo: name servers `hubspot`, `clay-gtm`, not
  hostnames, before switching to Opus / Sonnet 5.6; switch the beta header to
  `mcp-client-2026-11-21` only when a tool returns charts / screenshots, and send exactly one
  `mcp-client` header.

## Lab impact
ROADMAP 13 item edited: tool input schemas avoid nullable unions (optional property instead of
`anyOf [T, null]`, enums at the property's top level) so n8n 2.x MCP Client nodes keep the
options; every refusal (read-only mode, missing approval, budget) is an `isError` tool result
whose text starts with a stable `refused:` prefix so an agent can tell it from a vendor
failure (n8n 3.x admission refusals use the same channel); the server never relies on a
relaying n8n 2.x Server Trigger to carry `isError`. Research ROADMAP R8 SDK item ticked (no
change; re-check when n8n bumps the SDK pin). No code change this run.

## Sources
- https://registry.npmjs.org/@modelcontextprotocol/sdk — opened 2026-12-25 (dist-tags, release times)
- https://registry.npmjs.org/@modelcontextprotocol/sdk/-/sdk-1.32.3.tgz — downloaded and read 2026-12-25 (`dist/cjs/types.js`), not executed
- https://registry.npmjs.org/@n8n/n8n-nodes-langchain — opened 2026-12-25 (dist-tags)
- https://registry.npmjs.org/@n8n/n8n-nodes-langchain/-/n8n-nodes-langchain-2.50.19.tgz — downloaded and read 2026-12-25 (`package.json`, `nodes/mcp/shared/utils.js`, `nodes/mcp/McpClient/utils.js`, `nodes/mcp/McpTrigger/McpServer.js`, `protocol/MessageFormatter.js`), not executed
- https://registry.npmjs.org/@n8n/n8n-nodes-langchain/-/n8n-nodes-langchain-3.7.5.tgz — downloaded and read 2026-12-25 (same files, `McpTrigger.node.js`), not executed
- https://registry.npmjs.org/@n8n/n8n-nodes-langchain/-/n8n-nodes-langchain-3.8.1.tgz — downloaded and read 2026-12-25 (same files), not executed
- https://registry.npmjs.org/n8n — opened 2026-12-25 (dist-tags; 2.50.20 bundles nodes-langchain 2.50.19)
- https://platform.claude.com/docs/en/agents-and-tools/mcp-connector — opened 2026-12-25 (limitations, beta headers table, images, server-name validation)
- not reachable 2026-12-25: api.github.com for the MCP spec repository (session has no access); spec revisions after 2026-07-28 not checked
