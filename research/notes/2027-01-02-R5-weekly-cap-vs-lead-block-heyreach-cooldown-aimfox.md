# R5 · Weekly cap vs per-lead block: HeyReach Cooldown Mode, lead statuses, Aimfox limits over the API (2027-01-02)

## Question
How do HeyReach and Aimfox show a sender that hit the weekly invite cap, as opposed to one lead
that failed or was excluded? Does a HeyReach blacklist stop a lead already running in a
campaign? (Open R5 questions; help centres still blocked, so partly answered.)

## Findings
Reachability today: `help.heyreach.io`, `intercom.help`, `www.heyreach.io`,
`developer.unipile.com`, `blog.waalaxy.com`, `help.expandi.io` were refused by the run's proxy
(HTTP 403), `www.linkedin.com` ENOTFOUND. HeyReach help-centre facts below are **search
summaries, not opened**; code facts come from npm tarballs opened and read today.

**HeyReach: the weekly cap is a sender state ("Cooldown Mode"), not a lead state.**
- Help-centre article *How do connection request limits work in HeyReach* (search summary):
  HeyReach caps connection requests at **200 per sender per week, resetting on Monday**
  "to follow LinkedIn's weekly reset"; LinkedIn's own per-account limit can be lower and is
  not published. **Cooldown Mode** starts when *LinkedIn* refuses further requests because the
  sender went over its weekly limit on LinkedIn; HeyReach then stops that sender's requests
  until the next Monday and shows a ❄️ next to the sender. Cooldown Mode and Locks cannot be
  removed by the user. The reset *hour* is not in the summary; third-party reviews say
  "Monday 2 a.m. Pacific" (search summary) — i.e. ~10:00 UTC, not midnight UTC.
- Over the public API the matching signal is the sender object's
  `connectionRequestCooldown` (one of four cooldowns, R5 2026-12-12). That the two are the same
  thing is the lab's inference — no source ties the UI snowflake to the field.
- Per-lead outcomes live on the lead: `leadCampaignStatus` ∈ `Pending`, `InSequence`,
  `Paused`, `Finished`, `Failed`, `Excluded`, `PendingOrExcludedToBeCalculated`
  (`outbound-sdk` 0.25.1 map + caveats). `Excluded` = "kept out by an exclusion filter or
  exclusion list"; `PendingOrExcludedToBeCalculated` = not decided yet. So **exclusion is
  computed when the lead is picked up**, not only when it is added.
- InMail troubleshooting article (search summary): a campaign whose leads are all `Failed`
  shows *active but not sending*, and campaigns with a high failed-lead rate can **pause
  automatically**. So a run of `Failed` leads can silently stop a campaign — watch the
  campaign status too, not only leads.
- Campaign statuses (`outbound-sdk` 0.25.1): `DRAFT`, `SCHEDULED`, `STARTING`, `IN_PROGRESS`,
  `PAUSED`, `FINISHED`, `CANCELED`, `FAILED`. New in the wrapper: an HTTP error body with
  `errorCode: CAMPAIGN_API_NOT_ENABLED` means the account's campaign API is switched off
  (sequences cannot be read) — a setup error, not a transient one.

**Blacklisted lead already in a campaign — still open.** HeyReach's blog (*Blacklist is live*,
search summary) says both campaign-creation exclusions are on by default and cover leads and
companies (≤ 1,000 each per workspace in that post; the API note of 2026-11-30 had ≤ 100 per
add call). One third-party help page says an exclusion list applies before enrolment only
(search summary). The `Excluded` / `…ToBeCalculated` statuses suggest a lead not yet processed
would be excluded, but nothing states what happens to a lead already `InSequence`. Until
tested in a workspace, **blacklist *and* call `StopLeadInCampaign`** for a lead that must stop.

**Aimfox (`n8n-nodes-aimfox` 1.1.3, 2026-12-15, third-party).**
- The new v2 node rewrites the base URL to **Aimfox API v4** (flow builder: flows, assets,
  workflow templates); v1 nodes stay on API v2.
- Limits stay settable per account (`GET`/`PATCH /accounts/{id}/limits`, weekly
  `connectLimit` / `inmailLimit` 1–1,000, warm-up ramp — already in the 2026-10-26 note).
  New: **`POST /analytics/interactions`** counts views, connections, messages and replies per
  account in buckets from 15 minutes to 1 week (default last 24 h), optionally per campaign —
  enough to compute "sent this week vs limit" without keeping your own ledger.
- Webhook events: `account_logged_in` / `account_logged_out`, `connect`, `accepted`,
  `new_connection`, `message`, `message_request`, `inmail`, replies, `view`, campaign
  created / started / ended, label added. **No limit-reached or cooldown event**, so a cap hit
  is only visible by comparing interaction counts with the limit.
- Campaign create has `excludeActiveTargets` (default true: "skip profiles another active
  campaign is already targeting") and an exclude-previous-targets switch.

**Unipile (`@unipile/sdk` 2.88.0, 2026-12-29 vs 2.82.0).** No invite error slugs or limit
fields added in the generated types; the visible search change is Classic Jobs search now up
to 100 per page (was 50). The Unipile slug list and reset wording remain unopened.

## Apply
- In n8n, poll HeyReach senders and treat `connectionRequestCooldown` as "sender full until
  Monday": stop routing new connect-first leads to that sender instead of letting them pile up
  as `Pending`. Do not reset your own counter at Monday 00:00 UTC — wait until HeyReach clears
  the cooldown (reported ~Monday 10:00 UTC).
- Alert on campaign status as well as lead status: many `Failed` leads can auto-pause a
  HeyReach campaign while it still looks active.
- For a lead that must stop (reply on email, unsubscribe, customer), blacklist it **and** call
  `StopLeadInCampaign`; do not rely on the blacklist alone for leads already running.
- On Aimfox, build the "sent vs weekly limit" check from `/analytics/interactions` (1-week
  bucket per account) and set limits + warm-up via `PATCH /accounts/{id}/limits` once per new
  sender — re-sending warm-up settings restarts the ramp.

## Lab impact
- `projects/06-sequencer-sync` `InviteRules.full_until` releases a full sender at the week
  start **00:00 UTC**; HeyReach's cooldown reportedly ends Monday 2 a.m. Pacific. Next step:
  make the release hour configurable and let a vendor-reported sender cooldown (HeyReach
  `connectionRequestCooldown`) mark the sender full until the vendor clears it.
- ROADMAP R5: weekly-cap vs per-lead surfacing answered for HeyReach (help-centre summary +
  status map) and Aimfox (no event; interaction counts); Expandi / Waalaxy still unanswered.

## Sources
- https://registry.npmjs.org/-/v1/search?text=heyreach&size=50 — opened 2027-01-02
- https://registry.npmjs.org/outbound-sdk/-/outbound-sdk-0.25.1.tgz — opened 2027-01-02 (heyreach map + caveats, CHANGELOG 0.25.1)
- https://registry.npmjs.org/outbound-sdk/-/outbound-sdk-0.25.0.tgz — opened 2027-01-02 (diff base only)
- https://registry.npmjs.org/n8n-nodes-aimfox/-/n8n-nodes-aimfox-1.1.3.tgz — opened 2027-01-02
- https://registry.npmjs.org/@unipile/sdk/-/sdk-2.88.0.tgz — opened 2027-01-02 (diffed against 2.82.0)
- https://help.heyreach.io/en/articles/15128619-how-do-connection-request-limits-work-in-heyreach — search summary, not opened (proxy 403)
- https://help.heyreach.io/en/articles/14742230-inmails-in-heyreach-limitations-credits-and-troubleshooting — search summary, not opened
- https://www.heyreach.io/blog/blacklist-is-live — search summary, not opened
- https://intercom.help/reachyreach/en/articles/16794814-campaign-exclusion-rules — search summary, not opened
- https://breakcold.com/blog/heyreach-review — search summary, not opened ("Monday 2 a.m. Pacific")
- https://www.linkedin.com/help/linkedin/answer/a5483346 — ENOTFOUND 2027-01-02
