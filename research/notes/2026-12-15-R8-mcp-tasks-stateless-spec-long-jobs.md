# R8 · Long GTM jobs over MCP: Tasks, the stateless 2026-07-28 spec, and who supports it (2026-12-15)

## Question
Enrichment waterfalls, bulk pushes and AI-voice batches run far longer than an MCP client
waits: the n8n MCP Client node gives up after 60 s and the n8n Server Trigger after 120 s in
queue mode (2026-12-05 note). The lab's plan for project 13 was "job id + status tool".
Does MCP now have a protocol-level answer (Tasks), what changed in the newest spec revision,
and can the clients the owner uses (n8n, Claude's API connector) actually use it? Side
question from the open R8 items: does the new spec change how a server asks a person to
confirm a write (elicitation)?

Vendor doc hosts (developers.hubspot.com, docs.clay.com, university.clay.com, clay.com,
mcp.hubspot.com) still answer **403 from this environment's proxy** (2026-12-15), so the
HubSpot-remote and Clay-connector items stay open. Everything below is from the MCP spec
repository, the SDK packages and n8n's published package, read, not run.

## Findings

**1. MCP 2025-11-25 added Tasks (experimental) — a durable handle instead of a blocking call.**
- A server that declares `capabilities.tasks.requests.tools.call` lets the client add
  `task: { ttl }` to `tools/call`; the server answers at once with a `CreateTaskResult`
  (`taskId`, `status: working`, `ttl`, `pollInterval`), the client polls `tasks/get` and reads
  the result with `tasks/result`, which **blocks** until the task is terminal.
- Per tool, `execution.taskSupport` is `forbidden` (default), `optional` or `required`; a
  `required` tool called without a task MUST get `-32601`.
- Status: `working` → `input_required` → `completed` / `failed` / `cancelled`; terminal states
  never change. `tasks/cancel` MUST mark the task `cancelled` even if the work keeps running
  ("SHOULD attempt to stop") — cancelled does **not** mean nothing happened.
- After the `ttl` the server MAY delete the task and its result, whatever its status.
- Security: tasks MUST be bound to the authorization context when there is one; without it,
  task IDs must be unguessable and the server SHOULD NOT offer `tasks/list`.
- There is **no idempotency key** on task creation (the word does not appear in the page): if
  the `CreateTaskResult` is lost, a retried `tools/call` makes a second task.

**2. Seven months later the protocol changed shape: revision 2026-07-28 is stateless.**
From the revision's changelog:
- No `initialize` handshake and no `Mcp-Session-Id`; every request carries its protocol
  version and client capabilities in `_meta`; servers MUST implement `server/discover`.
  State that must span calls goes into **server-minted handles passed as ordinary tool
  arguments** (SEP-2567).
- SSE resumability is removed: "A broken response stream loses the in-flight request;
  clients **MUST** re-issue it as a new request with a new request ID." For a write tool that
  is exactly the double-write case unless the tool is idempotent on a caller key.
- **Tasks left the core** and became the official extension `io.modelcontextprotocol/tasks`
  (SEP-2663): the server decides per request whether to answer with a task
  (`resultType: "task"`) for any client that declared the extension — no per-request flag;
  `tasks/result` (blocking) and `tasks/list` are gone, `tasks/get` returns the result or error
  inline once terminal, and input goes in via `tasks/update`. The server MUST NOT return the
  handle until a `tasks/get` would resolve, and clients SHOULD persist task IDs durably so
  polling survives a restart (ext-tasks README). `tasks/get` is kept a pure idempotent read
  on purpose.
- **Elicitation is no longer a server-to-client request.** Under Multi Round-Trip Requests the
  server answers `InputRequiredResult` (`inputRequests` + an opaque `requestState`) and the
  client **retries the original call** with `inputResponses`. The server MUST treat
  `requestState` as attacker-controlled, integrity-protect it (HMAC / AEAD) when it affects
  business logic, SHOULD bind it to the principal, a short expiry and a digest of the
  request's parameters, and MUST enforce single use itself where it matters — the spec says
  these measures "do not by themselves guarantee single-use". A server MUST NOT put an
  elicitation in `inputRequests` for a client that did not declare elicitation.
- Roots, Sampling and Logging are deprecated; Dynamic Client Registration is deprecated in
  favour of Client ID Metadata Documents.

**3. Who speaks what (2026-12-15).**

| Party | Version | Protocol | Tasks |
|---|---|---|---|
| TypeScript SDK `@modelcontextprotocol/sdk` | 1.32.2 (2026-10-23, latest) | `LATEST_PROTOCOL_VERSION` 2025-11-25 | experimental core Tasks: `callToolStream`, `registerToolTask`; plain `callTool` **throws** for a `required` tool; `InMemoryTaskStore` "not suitable for production", binds tasks to a session id only |
| Python SDK `mcp` | 2.3.0 (2026-10-02) | knows 2026-07-28 (`MODERN_PROTOCOL_VERSIONS`) alongside the handshake versions | no task module in the package; an extension interface (SEP-2133) whose docstring names `tasks/get` as an example method |
| n8n `@n8n/n8n-nodes-langchain` | 3.5.8 (2026-12-14) | pins TS SDK **1.32.0** → 2025-11-25 at most | none: client built with `capabilities: {}`; the standalone MCP Client node calls `callTool` without listing tools first, so a `required` tool comes back `-32601` and an `optional` one blocks into the 60 s timeout |
| Claude API MCP connector | beta (page opened 2026-12-15) | — | "only tool calls are currently supported" — no tasks, no elicitation |

**4. What this means for a long GTM job today.** No client the owner uses will poll a task.
A server that needs n8n or the Claude connector to work must still return a **job handle as
an ordinary tool result** and expose a status tool — which is now also what the 2026-07-28
spec itself recommends for cross-call state ("server-minted handles passed as ordinary tool
arguments"). Native Tasks can be offered *in addition* (TS SDK `taskSupport: "optional"`, never
`required`) for clients that declare them.

## Apply
- n8n MCP Client node against a vendor server (HubSpot, Clay, Apollo): treat any call that
  can run longer than the node's `timeout` (default 60 s) as "maybe done". Do not wire an n8n
  retry onto it; follow with a read (search by email / id) before writing again. If the
  vendor's tool returns a job / task id (Clay's enrichment tools do — R1 2026-12-08), store it
  in the row and poll it from a later Schedule run instead of waiting inside the node.
- When a vendor announces "MCP Tasks support", check whether a tool is `taskSupport:
  required`: n8n 3.5.8 cannot call such a tool at all (`-32601` / thrown error) — keep the REST
  / HTTP Request path for that step.
- If the owner builds his own MCP server for clients (n8n Server Trigger or code): put the
  job id in the tool result text and add a `get_job_status` tool; that works for Claude, n8n
  and the new stateless spec alike.

## Lab impact
ROADMAP 13 item edited: long-running tools return a server-minted job handle as a plain
tool result plus a status tool (works on 2025-11-25 and the stateless 2026-07-28; native
Tasks only as `optional`, never `required`, since n8n cannot call those); every non-read tool
is idempotent on a caller key because 2026-07-28 makes clients re-issue a request whose
stream broke; confirmation on 2026-07-28 clients goes through MRTR with an HMAC-protected
`requestState` bound to principal + expiry + parameter digest and single use enforced in the
lab's own store. No code change this run.

## Sources
- https://raw.githubusercontent.com/modelcontextprotocol/modelcontextprotocol/main/docs/specification/2025-11-25/basic/utilities/tasks.mdx — opened 2026-12-15
- https://raw.githubusercontent.com/modelcontextprotocol/modelcontextprotocol/main/docs/specification/2026-07-28/changelog.mdx — opened 2026-12-15
- https://raw.githubusercontent.com/modelcontextprotocol/modelcontextprotocol/main/docs/specification/2026-07-28/basic/patterns/mrtr.mdx — opened 2026-12-15
- https://raw.githubusercontent.com/modelcontextprotocol/modelcontextprotocol/main/docs/extensions/tasks/overview.mdx — opened 2026-12-15
- https://raw.githubusercontent.com/modelcontextprotocol/modelcontextprotocol/main/docs/seps/2663-tasks-extension.mdx — opened 2026-12-15 (rationale for `tasks/get` / `tasks/update` split, durable creation)
- https://raw.githubusercontent.com/modelcontextprotocol/ext-tasks/main/README.md — opened 2026-12-15
- https://registry.npmjs.org/@modelcontextprotocol/sdk/-/sdk-1.32.2.tgz — downloaded and read 2026-12-15 (`client/index.js` `callTool` / `cacheToolMetadata`, `experimental/tasks/client.js`, `experimental/tasks/stores/in-memory.d.ts`, `experimental/tasks/mcp-server.d.ts`, `types.js`), not executed
- https://registry.npmjs.org/@n8n/n8n-nodes-langchain/-/n8n-nodes-langchain-3.5.8.tgz — downloaded and read 2026-12-15 (`package.json`, `nodes/mcp/McpClient/McpClient.node.js`, `nodes/mcp/shared/utils.js`), not executed
- https://pypi.org/pypi/mcp/2.3.0/json → `mcp-2.3.0-py3-none-any.whl` and `mcp-types` 2.3.0 wheel — downloaded and read 2026-12-15 (`mcp/server/extension.py`, `mcp_types/version.py`), not executed
- https://registry.npmjs.org/@hubspot/mcp-server — opened 2026-12-15 (latest still 0.4.0)
- https://platform.claude.com/docs/en/agents-and-tools/mcp-connector — opened 2026-12-15 (limitations: tool calls only)
- not reachable 2026-12-15 (proxy 403): developers.hubspot.com, mcp.hubspot.com, docs.clay.com, university.clay.com, www.clay.com
