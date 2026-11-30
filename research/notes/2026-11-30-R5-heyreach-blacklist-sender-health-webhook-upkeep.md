# R5 · HeyReach blacklist, sender health and webhook upkeep over the public API (2026-11-30)

## Question
1. Can an email-side "do not contact" (unsubscribe, bounce, customer, competitor) be pushed
   into HeyReach over its API, so LinkedIn steps stop for the same person, or does that
   need a UI list?
2. What does HeyReach's public API expose for sender-account health and for looking after
   its own webhooks (pause, delete, shared secret)? Before this run the lab only knew the
   add-leads / read-back calls (R5 2026-10-26, 2026-11-06).
3. Expandi: is there any API / webhook surface to build against (open question since
   2026-10-26)?

## Findings
Method: heyreach.io, docs.heyreach.io (the `llms.txt` / `openapi.json` that a package below
cites as HeyReach's official reference), linkedin.com, expandi.io and docs.getcargo.ai all
failed DNS from this run (`ENOTFOUND`, 2026-11-30). Read instead, not executed: two npm
packages published by **third parties** that wrap HeyReach's public API —
`@superagnt/heyreach-outreach` 2.0.19 (published 2026-11-24, 84 operations with
per-parameter descriptions) and `@slates-integrations/heyreach` 0.3.0 (2026-10-14, its own
`docs/SPEC.md` + `src/lib/client.ts` from the source map). Neither is HeyReach's own code, so
every path below is "as two wrappers call it", not confirmed against HeyReach's docs. No live
API call was made.

**The public surface is much larger than the n8n endpoint.** Both wrappers use
`https://api.heyreach.io/api/public` with header `X-API-KEY`. The superagnt plugin lists
84 operations, among them (method + path as it calls them):

| Area | Calls | What matters |
|---|---|---|
| Lead blacklist | `POST /blacklist/AddLeads`, `/blacklist/RemoveLeads`, `/blacklist/GetLeads` | 1–100 leads per call, "each with at least one identifier" |
| Company blacklist | `POST /blacklist/AddCompanies`, `/RemoveCompanies`, `/GetCompanies` | |
| Campaign settings | `POST /campaign/UpdateSettings` (also on `/campaign/Create`) | `excludeFromLeadBlacklist`, `excludeFromCompanyBlacklist`, `excludeContactedFromOtherCampaigns`, `excludeHasOtherAccConversations`, `excludeContactedFromSenderInOtherCampaign`, `excludeListId` (must differ from the campaign's own list); `name` + current `linkedInUserListId` are required, so an update has to resend them |
| Stop one lead | `POST /campaign/StopLeadInCampaign` | `leadMemberId` **or** `leadUrl` (profile URL) |
| Sender health | `GET /li_account/GetAccountStatus/{accountId}`, `POST /li_account/Reconnect`, `/ReloginSalesNavigator`, `/Resync`, `/UpdateProxy` | status body not described in either package |
| Already connected? | `POST /MyNetwork/IsConnection` (`senderAccountId` + profile URL or LinkedIn id) | |
| Webhooks | `POST /webhooks/CreateWebhook`, `GET /webhooks/GetWebhookById`, `POST /webhooks/GetAllWebhooks` (≤ 100 per page), `PATCH /webhooks/UpdateWebhook`, `DELETE /webhooks/DeleteWebhook` | `isActive: false` pauses a hook; HeyReach **refuses to delete an active hook**; `customHeaders: [{name, value}]` are sent with each delivery but are "not documented on writes" — read back with `includeCustomHeaders: true` to confirm they were kept |
| Inbox polling | `POST /inbox/GetConversationsV3` | cursor paging, `limit` ≤ 100, `from` / `to` bound `lastMessageAt` (UTC); "an edited cursor is a 400" |
| Lead fields | `PATCH /campaign/UpdateLeadCustomFields/campaigns/{campaignId}/leads/custom-fields` (and a list variant) | ≤ 100 fields, names ≤ 128 chars, values ≤ 2,048; **a null or empty value deletes the field** |
| Reporting | `POST /stats/GetOverallStatsByCampaign` | `campaignIds` / `accountIds` required, `[]` = all |
| Email finder | `POST /enrichment/enrich-email` → `GET /enrichment/enrich-email/check-job/{jobId}` | async job |
| Agency admin | `/management/organizations/...` workspaces, per-workspace API keys, users, sender accounts moved between workspaces | organization-scoped key |

The two wrappers disagree on webhook paths: superagnt calls `/webhooks/CreateWebhook`
(the same path the vendor n8n node used, R5 2026-10-26); slates calls `/webhook/Create` and
`/webhook/GetAll`. Trust the vendor-node path until docs can be opened.

**Resume-on-add defaults to on.** slates' client defaults `resumeFinishedCampaign` and
`resumePausedCampaign` to `true`, and its SPEC says this is to keep HeyReach's behaviour;
superagnt's description says a paused campaign is resumed before the leads are added. So a
Clay / n8n push into a campaign you paused (because a sender is restricted, say) starts it
again unless both flags are sent as `false`. The lab's `HeyReachAdapter.public` already sends
both as `false` (2026-11-06).

**Cross-channel suppression is possible, one-way.** Answer to Q1: an email unsubscribe can
become `POST /blacklist/AddLeads` (batches of ≤ 100), but the blacklist only filters leads
in campaigns that have `excludeFromLeadBlacklist` set. For a lead who is *already running* in
a campaign, neither package says the blacklist stops them, so the safe pattern is both:
`StopLeadInCampaign` for every campaign `GetCampaignsForLead` returns, then `AddLeads` to
the blacklist so later imports skip them. This answers the "Smartlead ↔ HeyReach reply
stop" gap from our side: don't rely on the native sync, push the stop yourself.

**Sender health has to be polled.** The webhook event list (R5 2026-10-26) has no
"account logged out / restricted" event — unlike Aimfox's `account_logged_out`.
`GetAccountStatus/{accountId}` is the only signal in the API; its status values are not in
either package, so the alert should fire on "anything other than the value seen on a healthy
account" until the enum is known.

**Expandi (search summaries only, not opened).** Search results (expandi.io blog, an Expandi
Academy page and a Cargo integration page) describe: outgoing webhooks added per event under
LinkedIn Settings → Webhooks; an *incoming* webhook per campaign ("Assign people by using a
webhook") whose unique URL carries the credentials — so the URL itself is the secret; and
webhooks on every plan. No REST API reference, event list or payload schema was found, and
there is still no Expandi package on npm (checked 2026-11-30). Not usable as an adapter
target yet.

## Apply
- **One suppression push for both channels.** In the n8n flow that handles an email
  unsubscribe / hard bounce / "not interested": HTTP Request `POST /campaign/GetCampaignsForLead`
  (by profile URL or email) → for each campaign `POST /campaign/StopLeadInCampaign` with
  `leadUrl` → `POST /blacklist/AddLeads` (batch ≤ 100). Then switch on
  `excludeFromLeadBlacklist` and `excludeFromCompanyBlacklist` in every campaign (UI or
  `UpdateSettings`), or the blacklist filters nothing.
- **Never let an import restart a campaign.** On every `AddLeadsToCampaignV2` call from
  Clay's HTTP API column or n8n, send `"resumePausedCampaign": false,
  "resumeFinishedCampaign": false` explicitly.
- **Sender watchdog.** n8n Schedule (hourly) → `POST /li_account/GetAll` → per sender
  `GET /li_account/GetAccountStatus/{id}` → Telegram alert when the status differs from the
  healthy baseline you recorded; HeyReach sends no webhook for a logged-out sender.
- **Webhook hygiene.** Create HeyReach hooks over the API with
  `customHeaders: [{"name": "X-Webhook-Secret", "value": "<random>"}]`, read them back with
  `includeCustomHeaders: true` (writes are undocumented), and check the header with n8n Header
  Auth. To remove a hook, `UpdateWebhook isActive=false` first — deleting an active one is
  refused.
- **Missed replies backstop.** Daily `GetConversationsV3` with `from` = last run, pages of
  100 by cursor, compared with the replies your webhook flow logged.

## Lab impact
- 06 sequencer sync: add a LinkedIn suppression plan — for each suppressed person, stop in
  every HeyReach campaign the membership read-back shows, then blacklist (≤ 100 per call);
  report campaigns whose `excludeFromLeadBlacklist` is off as "blacklist not enforced".
  Added to the existing 06 LinkedIn item in `ROADMAP.md` and to `next_steps`.
- 09 reliability watchdog: HeyReach sender status (polled) and inactive webhooks join the
  vendor-side silent-failure inputs already listed for Instantly / Firecrawl.
- `known_gaps`: HeyReach public-API shapes now come from three third-party packages
  (heyreach-cli, superagnt, slates) and still none from HeyReach's docs.

## Sources
- https://registry.npmjs.org/@superagnt/heyreach-outreach/-/heyreach-outreach-2.0.19.tgz — opened 2026-11-30 (third-party; `index.js` tool definitions, `README.md`)
- https://registry.npmjs.org/@slates-integrations/heyreach/-/heyreach-0.3.0.tgz — opened 2026-11-30 (third-party; `docs/SPEC.md`, `src/lib/client.ts` in the source map)
- https://registry.npmjs.org/heyreach-mcp-campaign/-/heyreach-mcp-campaign-1.0.6.tgz — opened 2026-11-30 (third-party; nothing on blacklist / account status / webhooks)
- https://registry.npmjs.org/-/v1/search?text=expandi — opened 2026-11-30 (no Expandi package)
- https://expandi.io/blog/webhook-vs-api/, https://academy.expandi.io/l/pdp/best-practices-for-inviting-team-members-and-customers-to-your-workspace21, https://expandi.io/blog/clay-expandi-integration/, https://docs.getcargo.ai/integration/expandi — search summary, not opened (expandi.io and docs.getcargo.ai DNS-blocked)
- https://docs.heyreach.io/llms.txt, https://docs.heyreach.io/openapi.json, https://www.linkedin.com/help/linkedin/answer/a5475 — not reachable 2026-11-30 (DNS), not used
