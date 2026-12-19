# R3 · ZeroBounce Verify+ and sub-status map, MillionVerifier's documented API schema (2026-12-19)

## Question
Two open R3 points: (1) ZeroBounce `ai_agent_mailbox` and `verify_plus`. Which `status` does
the sub-status come with, and what does Verify+ do to an address (open since 2026-12-10)?
(2) MillionVerifier: the full `resultcode` ↔ `result` table, error path and limits from its
own docs. Its docs have been blocked on 2026-10-24, 2026-11-15 and 2026-11-27.

## Findings
Method: vendor docs hosts were refused again by the session's network policy (www.zerobounce.net,
api-docs.icypeas.com, developer.millionverifier.com, www/help.millionverifier.com,
trestleiq.com, trestle-api.redoc.ly). Packages published since the last R3 run were
downloaded from registry.npmjs.org and read, not executed. Nothing was called against a live API.

**ZeroBounce MCP `@zerobounce/mcp` 0.8.0 (vendor, 2026-12-03). The README's status section
cites ZeroBounce's v2 status-codes page.** The 2026-12-10 run read only the tool list. The
same README also maps each sub-status to its status:

| `status` | `sub_status` |
| --- | --- |
| `valid` | `alias_address`, `leading_period_removed`, `alternate`, `gold`, `accept_all`, `role_based_accept_all`, **`ai_agent_mailbox`**, **`allowed`** |
| `invalid` | `does_not_accept_mail`, `failed_syntax_check`, `possible_typo`, `mailbox_not_found`, `no_dns_entries`, `mailbox_quota_exceeded`, `unroutable_ip_address` |
| `catch-all` | **`ai_agent_mailbox`** |
| `do_not_mail` | `role_based`, `disposable`, `role_based_catch_all`, `mx_forward`, `global_suppression`, `possible_trap`, `toxic`, **`blocked`** |
| `unknown` | `antispam_system`, `exception_occurred`, `failed_smtp_connection`, `forcible_disconnect`, `greylisted`, `mail_server_did_not_respond`, `mail_server_temporary_error`, `timeout_exceeded` |

- `ai_agent_mailbox` comes with `valid` **or** `catch-all`, never with `do_not_mail`.
  Neither package explains what it means beyond the name.
- **`valid` / `allowed` and `do_not_mail` / `blocked` come from your own custom filters.**
  "An address that matches an `allow` rule is returned as `valid` / `allowed`". That is the
  account owner's own rule, not a mailbox check.
- `sub_status` "is empty when there is nothing to add, and not every `invalid` or `unknown`
  result has one". `spamtrap` and `abuse` have no sub-status in the table.

**ZeroBounce n8n node `@zerobounce/n8n-nodes-zerobounce` 1.1.9 (vendor, 2026-12-14). Compared
with 1.1.7, read 2026-12-10:**
- The Verify+ field description was rewritten. 1.1.7 said only that it "overrides the account
  settings". 1.1.9 says: "Whether to use Verify+ for this validation, even when it is disabled
  or set to prompt in your ZeroBounce account settings. **Turning this off does not disable
  Verify+ if your account is set to enable it for all validations. Verify+ may send a test
  email to some addresses to confirm they are valid.**" The `verify_plus: false` field in the
  request does not switch it off: the account setting wins.
- New bulk options in 1.1.9: `verify_plus` and `allow_phase_2` on send-file, and `download_type`
  on get-file. "Allow Phase 2: Whether to validate catch-all emails in a second phase after
  the initial validation. Requires Verify+ … and only runs when the initial validation finds
  **more than 5 catch-all emails**." Download types: `phase_1`, `phase_2` (only the catch-all
  phase), `combined`. Phase 2 and combined are "only available once phase 2 of the file is
  complete".
- A third-party guide says Phase 2 needs at least 10 catch-alls and can take up to 48 h. This
  is a search summary, not opened, and it disagrees with the vendor node's "more than 5". No
  opened source gives a credit price for Verify+ or Phase 2.
- Single and batch validate handling is unchanged (the `validation.handler.js` diff is empty).
  Batch `errors[]` entries still come out as items without `status` (R3 2026-12-10).
- The credential now limits where the key can be sent from n8n's HTTP Request node:
  `allowedHttpRequestDomains` defaults to `domains` with `*.zerobounce.net`. Bulk errors now
  carry the API response with `api_key` redacted.

**MillionVerifier: third-party `@corsair-dev/millionverifier` 0.1.0 (2026-12-09). It embeds a
spec it marks `source: https://developer.millionverifier.com/`, `fetched: 2026-12-08`.**
Field descriptions are quoted from that spec, so they are close to first-party but read through
a third party.
- Single check `GET /api/v3` with `email` and `timeout` (integer 2–60 s, "Default timeout is
  20 seconds"). Response fields: `email`, `quality`, `result`, **`resultcode`: "1 (ok),
  2 (catch_all), 3 (unknown), 4 (error), 5 (disposable), 6 (invalid)"**, `subresult`, `free`,
  `role`, `didyoumean`, `credits` (remaining), `executiontime` (ms), `error` ("if result is
  'error'") and **`livemode`** ("whether the request was made with a real or demo API key").
  The spec gives no value lists for `quality` or `subresult`.
- Errors come back as data. The package treats a body with `result: "error"`, or an `error`
  string without `file_id` / `files` / `result`, as a failure. It derives a status from the
  message text: api key → 401, insufficient credits → 402, blocked → 403, not found → 404,
  internal → 500, otherwise 400. MillionVerifier does not send those codes. This confirms the
  2026-11-15 note: HTTP 200 does not mean success.
- Credits: `GET /api/v3/credits` → `credits`, `bulk_credits` ("same as credits"),
  `renewing_credits`, `plan`. The package's own description says a single check "costs
  1 credit, except risky results (catch_all, unknown)". That is Corsair's wording, not a
  quoted doc line.
- Bulk `bulkapi/v2`: `upload` (the package caps one call at 10,000 emails / 5,000,000
  characters, other CSV columns kept), `fileinfo`, `filelist` (≤ 50 per page), `download`,
  `stop` and `delete`. `fileinfo` counts `ok`, `catch_all`, `disposable`, `invalid`,
  `unknown`, `verified`, `unverified`, **`reverify`** ("amount of emails that needs to be
  reverified"), `credit` and `estimated_time_sec`. File states are `in_progress`, `error`,
  `finished`, `canceled`, `paused` and `in_queue_to_start`. Download filters are `ok`,
  `ok_and_catch_all`, `unknown`, `invalid`, `all` and `custom` (statuses + `free` / `role`
  0/1). There is still no webhook. Uploaded lists stay stored until `delete`.
- The API key is sent as a query parameter on every call, as on the single endpoint, so it
  ends up in URL logs. The package retries 429 three times (1 s, ×2, honours `Retry-After`).
  It publishes no numeric rate limit.

**Not answered:**
- Trestle: the newer `@pipedream/trestle` 0.1.2 (2026-10-28) only shows the paths
  `/3.0/phone_intel/`, `/1.1/real_contact` and `/3.2/phone` with `api_key` as a query
  parameter. It has no `line_type` enum and no price.
- Icypeas: `@corsair-dev/icypeas` 0.1.1 still has no result-statuses table, so whether
  `DEBITED_NOT_FOUND` is billed is still unknown.

## Apply
- **ZeroBounce Verify+: check the account setting before running cold lists.** If it is set
  to enable Verify+ for all validations, sending `verify_plus: false` from n8n / Clay does not
  turn it off. ZeroBounce "may send a test email" to the prospect before your first touch. Set
  it to off or prompt in the dashboard, and turn it on per request only where you accept that.
- Treat `valid` / `allowed` as your own allow-list, not a check. In Clay / n8n, branch on
  `sub_status` and send those through normal verification rules, or tag them, so one broad
  allow rule does not route unchecked addresses to send. `do_not_mail` / `blocked` is likewise
  your own block rule (correct to suppress).
- ZeroBounce bulk with Phase 2: download `phase_1` for the clean list right away and fetch
  `phase_2` later for the rescued catch-alls. With 5 or fewer catch-alls in a file (vendor
  node), Phase 2 does not run, so do not wait for it.
- MillionVerifier in n8n: branch on `resultcode` (1 send; 2 catch-all cohort; 3 re-check
  later; 4 error → retry / alert, never "invalid"; 5 / 6 drop), not on the HTTP status. Also
  check `livemode` is `true`: a demo key returns believable results. Put the key in an n8n Query Auth
  credential, not a plain query-parameter field, so it is not copied into execution data.
- MillionVerifier bulk: after `finished`, read `reverify` and `unknown` from `fileinfo`.
  Re-run those rows later instead of dropping them.

## Lab impact
04: the ZeroBounce mapper's comment on `ai_agent_mailbox` is now outdated. It comes with
`valid` or `catch-all` (both already held from `verified`). Add `allowed` as a sub-status that
keeps `valid` from counting as verified (the owner's own filter, not a mailbox check). Add a
MillionVerifier result mapper keyed on `resultcode` 1–6: 4 / `error` raises as not checked,
and `livemode: false` is refused. ZeroBounce `verify_plus` stays off in any lab request
builder, with a note that the account setting overrides it.

## Sources
- https://registry.npmjs.org/@zerobounce/mcp/-/mcp-0.8.0.tgz — opened (README "Status Values" / "Sub-Status Values", `dist/index.js` tool schemas) 2026-12-19
- https://registry.npmjs.org/@zerobounce/n8n-nodes-zerobounce/-/n8n-nodes-zerobounce-1.1.9.tgz — opened (`fields/verify-plus.field.js`, `fields/allow-phase-2.field.js`, `fields/download-type.field.js`, `utils/bulk.utils.js`, credentials), diffed against 1.1.7 — 2026-12-19
- https://registry.npmjs.org/@zerobounce/n8n-nodes-zerobounce/-/n8n-nodes-zerobounce-1.1.7.tgz — opened (diff base) 2026-12-19
- https://registry.npmjs.org/@corsair-dev/millionverifier/-/millionverifier-0.1.0.tgz — opened (README, `dist/index.js` embedded spec + error handling) 2026-12-19
- https://registry.npmjs.org/@corsair-dev/icypeas/-/icypeas-0.1.1.tgz — opened (`dist/index.js`, searched for status / billing text) 2026-12-19
- https://registry.npmjs.org/@pipedream/trestle/-/trestle-0.1.2.tgz — opened (`trestle.app.mjs`, phone-validation action) 2026-12-19
- https://registry.npmjs.org/-/v1/search (millionverifier, trestle, icypeas, zerobounce, neverbounce, prospeo, findymail, leadmagic, bounceban) — opened 2026-12-19
- https://zerobounce.net/docs/email-list-validation/verify-plus, https://prospeo.io/s/zerobounce-catch-all — search summary, not opened (Phase 2 "at least 10 catch-alls", "up to 48 hours")
- www.zerobounce.net, api-docs.icypeas.com, developer.millionverifier.com, www.millionverifier.com, help.millionverifier.com, trestleiq.com, trestle-api.redoc.ly — not reachable from the run environment 2026-12-19, not used
