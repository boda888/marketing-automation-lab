# R6 · Pausing and resuming the email step around a call (2026-12-13)

## Question
"Call when engaged", the open half: when an engaged lead gets a call task, how do
practitioners hold the email sequence in Smartlead / Instantly / lemlist so the next email
does not cross the call, and how does the call outcome resume or stop it? Which API calls
exist per lead, what scope do they have, and what has no API at all?

## Findings
Method: the vendors' doc and help hosts (helpcenter.smartlead.ai, api.smartlead.ai,
api.instantly.ai, developer.lemlist.com, help.lemlist.com) and the regulators' hosts
(ecfr.gov, fcc.gov, federalregister.gov, legislation.gov.uk) all fail from this session
(proxy 403 or `ENOTFOUND`, 2026-12-13), so the compliance question stays open. I read three
npm packages instead and ran none of their code:

- `@smartlead/cli` 0.1.0. Its repository is `github.com/Smartlead-Public/smartlead-cli`,
  so I treat it as Smartlead's own CLI.
- `@instantlyai/cli` 0.3.0 (2026-12-09), Instantly's official CLI. R4 2026-12-11 already
  read its workflow skill. This time I read the lead and subsequence commands.
- `@corsair-dev/lemlist` 0.1.0 (2026-11-20). This is third-party. Its endpoint catalogue
  and zod schemas were generated from lemlist's API. `@lemlist-official/cli` 0.4.0 loads
  `developer.lemlist.com/api-reference/openapi/v2.json` at run time, which is blocked here.

**Smartlead has a per-lead pause, scoped to one campaign.** It is
`POST /campaigns/{campaign_id}/leads/{lead_id}/pause` with no body, and
`POST /campaigns/{campaign_id}/leads/{lead_id}/resume` with an optional
`{resume_lead_with_delay_days: n}`. A second resume path exists for the inbox:
`PATCH /master-inbox/resume-lead {email_lead_map_id, campaign_id, resume_delay_days}`. It
takes the *lead-map* id, not the lead id.

You can also pause while setting a category, with
`POST /campaigns/{id}/leads/{lead_id}/category {category_id, pause_lead: true}`. Lead status
filters are `STARTED | INPROGRESS | COMPLETED | PAUSED | STOPPED | BLOCKED`, so a reconcile
can list `PAUSED` leads per campaign and find any your system forgot to resume.

Stopping has two calls, one per campaign and one global:
`POST /campaigns/{id}/leads/{lead_id}/unsubscribe` and `POST /leads/{lead_id}/unsubscribe`.

The help-centre article (search summary only, not opened) says a resumed lead is timed from
its last email plus that step's delay. A short call hold therefore shifts the whole
remaining sequence; it does not skip a step.

**Instantly has no per-lead pause in its official CLI.** The only `pause` / `resume`
commands are for whole campaigns, subsequences, email accounts and Lead Finder agents. Per
lead you can:
- `PATCH /leads/{id}` with `lt_interest_status`. Instantly's codes are interested 1,
  meeting_booked 2, meeting_completed 3, won 4, out_of_office 0, not_interested −1,
  wrong_person −2, lost −3, no_show −4. Its own "meeting booked → stop normal sequence"
  pattern uses meeting_booked 2 as the stop.
- `POST /leads/subsequence/move {id, subsequence_id}` (one lead per call).
- `POST /leads/subsequence/remove`. The vendor warns this "returns the lead to the parent
  campaign" and is "not a general stop-sending operation".
- `POST /leads/move` to another campaign. From an assistant (MCP), this only works into a
  draft or paused campaign.

Subsequences can be triggered by `crm_status` (the same interest codes), `lead_activity` or
`reply_contains`. A "hold for a call" in Instantly is therefore either stop (an interest
status) or a hand-built detour (move into a waiting subsequence). Neither is a pause that
resumes in place.

**lemlist has a per-lead pause, and the campaign is optional.** Pause is
`POST /leads/pause/{leadId}?campaignId=…` and resume is
`POST /leads/start/{leadId}?campaignId=…`. Both answer with an *array* of lead records. My
inference, not checked: without `campaignId` the call acts on every campaign the lead is
in. Send `campaignId` unless you mean that.

Interest has campaign-scoped and global variants:
`POST /campaigns/{id}/leads/{leadIdOrEmail}/interested|notinterested` and
`POST /leads/interested|notinterested/{leadIdOrEmail}`. Campaign settings include
`stopOnEmailReplied`, `stopOnMeetingBooked`, `stopOnLinkClicked` and
`leadsPausedByInterest`, plus `onMeetingBooked.campaignProgress` = `continue | pause | stop`
with `propagateProgressToCompany`, and AI reply scoring with
`onInterestedReply.pauseAllCampaignsForLead / pauseCampaignForCompany /
pauseAllCampaignsForCompany`.

lemlist also has a native call step. Sequence `taskType` includes `phone`, and activities
include `aircallCreated`, `aircallDone`, `aircallEnded`, `aircallIgnored`,
`aircallInterested` and `aircallNotInterested`. In lemlist a call can be a step *inside*
the sequence. That is exactly the blocking design PRACTICE warns about when callers fall
behind. Search summaries (not opened) say the Aircall integration needs ≥ 3 Aircall seats,
and that a logged outcome can stop or adjust the sequence.

**Practitioner pattern.** Search summaries (not opened) include a Clay community thread
"how to pause Smartlead sequences for leads via API", Zapier templates "pause sequence when
a customer books a call", and n8n Smartlead community nodes with Lead Management → Pause /
Resume. I found no published n8n flow that pauses on call-task open and resumes on the
outcome. The pattern people describe is: pause when the task opens, then map the outcome to
resume / stop / keep paused. None of what I saw has a deadline on the hold, so a forgotten
task leaves the lead paused for good.

## Apply
- Smartlead + calls: when a call task opens, `POST …/leads/{lead_id}/pause` for that
  campaign only. When the outcome arrives, either resume
  (`resume_lead_with_delay_days: 0`–`1` after no-answer or voicemail) or stop
  (`…/unsubscribe` for that campaign on not-interested or meeting). Add a daily n8n check:
  list `PAUSED` leads per campaign → any lead with no open call task gets resumed. That
  fixes the forgotten-pause failure.
- lemlist: always pass `campaignId` to `/leads/pause` and `/leads/start`. If you use the
  native Aircall call step, keep it off the critical path for leads your callers can't
  reach within a day. A call step blocks every later step for that lead.
- Instantly: don't fake a pause. Either let email continue and space the call (call within
  the gap before the next step), or stop with an interest status (2 = meeting booked,
  −1 = not interested) scoped to the campaign. Don't use "remove from subsequence" as a
  stop.
- Put a deadline on every hold, e.g. 2 working days: the lead resumes automatically if the
  call never happens. Measure "leads paused > 2 days" weekly.

## Lab impact
ROADMAP 14 item 3 ("call outcome → sequence") now names the vendor operations:

- A sequence-hold plan per lead: pause on task open with a lease, resume on a
  no-answer / voicemail / callback-expired outcome or when the lease expires, stop on
  meeting / not interested / DNC.
- Vendor request builders:
  - Smartlead: pause / resume with delay / per-campaign unsubscribe.
  - lemlist: pause / start, always with `campaignId`.
  - Instantly: no pause, so `hold` degrades to `continue` and `stop` maps to an
    interest-status code.
- A reconcile of vendor `PAUSED` leads against open holds.

`next_steps` for 14 edited accordingly.

## Sources
- https://registry.npmjs.org/@smartlead/cli/-/cli-0.1.0.tgz (dist/commands/leads.js, inbox.js, campaigns.js, README.md) — opened 2026-12-13
- https://registry.npmjs.org/@instantlyai/cli/-/cli-0.3.0.tgz (dist/index.js lead / subsequence commands, skills/instantly-workflows/references/patterns.md) — opened 2026-12-13
- https://registry.npmjs.org/@corsair-dev/lemlist/-/lemlist-0.1.0.tgz (dist/index.js endpoints + schemas, dist/endpoints/types.d.ts) — opened 2026-12-13
- https://registry.npmjs.org/@lemlist-official/cli/-/cli-0.4.0.tgz (OpenAPI URL only) — opened 2026-12-13
- https://registry.npmjs.org/-/v1/search?text=smartlead&size=40 and ?text=lemlist&size=30 — opened 2026-12-13
- https://helpcenter.smartlead.ai/en/articles/89-how-to-pause-and-resume-a-lead-in-a-smartlead-campaign — search summary, not opened
- https://help.lemlist.com/en/articles/4574575-add-a-call-to-your-sequence — search summary, not opened (fetch: ENOTFOUND)
- https://community.clay.com/x/support/ulukuhlg2lti/how-to-pause-smartlead-sequences-for-leads-via-api — search summary, not opened
- Not reachable 2026-12-13: www.ecfr.gov, docs.fcc.gov, www.fcc.gov, www.federalregister.gov, www.law.cornell.edu, www.legislation.gov.uk, ico.org.uk, eur-lex.europa.eu, docs.retellai.com, docs.vapi.ai, developer.lemlist.com, api.instantly.ai, api.smartlead.ai, helpcenter.smartlead.ai, help.lemlist.com
