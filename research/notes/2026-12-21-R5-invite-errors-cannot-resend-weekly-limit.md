# R5 · What a LinkedIn invite error means: `cannot_resend_yet`, 429 and the weekly cap (2026-12-21)

## Question
1. What exactly does an invite rejected with `cannot_resend_yet` mean? Is it the sender's
   weekly limit (how the lab's `InviteLedger` reads it since 2026-11-17), the recipient, or
   something else? (open since 2026-11-17)
2. How do production LinkedIn outreach engines tell a sender-wide weekly cap apart from a
   per-lead block, and does any vendor API warn before the cap is hit?

## Findings
Method: LinkedIn Help, developer.unipile.com, docs.heyreach.io, expandi.io and every other
vendor host still fail from this session (proxy 403 / `ENOTFOUND`, 2026-12-21). GitHub code
search found **94** files that mention `cannot_resend_yet`. I read the error-handling code of
four open-source outreach engines that send LinkedIn invites through Unipile or their own
Voyager client, and the vendor's `@unipile/sdk`. I read the code and ran none of it. The
engines are **third-party**. Their comments record what their authors saw in production.
These are practitioner reports, not LinkedIn's wording.

**Error body shape.** Unipile errors are RFC 7807 problem JSON. The machine code is in
`type` as `errors/<slug>` and `detail` holds the text. Two engines parse it that way
(openoutbound `toUnipileError`, Omentir `LinkedInResponseError`). Slugs seen in that code:
`errors/cannot_resend_yet`, `errors/already_invited_recently`, `errors/too_many_requests`,
`errors/too_many_characters`, `limit_exceeded`. The vendor SDK's types list no error bodies,
so the full slug set is still unconfirmed first-party.

**`cannot_resend_yet` is ambiguous. The four engines read it four different ways:**
| Engine | Reads it as | Action |
|---|---|---|
| openoutbound (`unipile-client.ts`) | account rate limit, same class as 429 | back the **whole sender** off 24 h (1 h for other limits) unless `Retry-After` says otherwise |
| Omentir (`outreach-rules.ts`) | one code for three cases: (1) this recipient has a pending / withdrawn invite, "LinkedIn blocks re-invites for weeks"; (2) the weekly limit; (3) a free account's personalised-note quota is spent | retry once **without the note**; count the sender as limited only after **3 distinct leads** fail within 24 h with no successful invite in between (a success clears the tally) |
| heylead (`linkedin-outreach-mcp`, `executors.py`) | already invited | treat as **success** for that lead |
| linkedin-go (`provider_rejection.go`) | per-recipient resend cooldown, separate from `WEEKLY_CONNECTIONS_LIMIT_REACHED` / `MAX_INVITATION_SENT` (Voyager codes, "as observed in Waalaxy's connect error handling") | per-lead reason `cannot_resend_yet`; weekly cap is its own reason `invitation_limit` |

Omentir records the cost of the sender-wide reading: on 2026-07-13 **one** such rejection
"paused a healthy account for a week and emailed the customer a false limit warning". Its
code comment says a single rejection "is usually (1) or (3)". A real weekly limit rejects
every recipient, even a bare invite.

**The weekly cap shows up as 429 `too_many_requests`.** Omentir: "LinkedIn answers every
invite with HTTP 429 once the account has used its week of invitations… a single one is
evidence about the account". Before Omentir treated it that way, retrying lead by lead
"kept sending invites into the limit every few minutes with the owner never told". In
2026-11, **836 failed invites on one account in five days and 353 on another**, both
"cleared the following Monday". That is one team's observation of a calendar-week reset, not
a rolling 7 days. Omentir applies this only to connect steps: a rate-limited message does
not stop invites.

**Free-account note limits.** Omentir caps notes at 200 characters ("free LinkedIn accounts
reject invitation notes over ~200 characters", `errors/too_many_characters`). It cuts at the
last full sentence, or sends a bare invite. An over-long note fails the whole invite.
linkedin-go maps `PERSONALIZED_INVITATION_LIMIT_REACHED` / `NOTE_UNAVAILABLE` to "note
unavailable" and keeps it apart from the weekly cap.

**New first-party early warning: `usage_threshold`.** `@unipile/sdk` **2.82.0** (published
2026-12-10; absent in 2.66.0, read 2026-11-17) adds `specifics.usage_threshold` to the 201
answer of `POST /v2/{account_id}/users/me/relation-requests`. It is "Invitation usage
threshold reported by LinkedIn, expressed as a percentage of the provider limit (for example,
50, 75, 90 or 95). Only returned when LinkedIn signals a threshold after sending an
invitation. This is not a continuously updated usage percentage." So a sender's ledger can
learn it is at 90 % of LinkedIn's own limit before the 429s start.

**Unknown outcomes.** openoutbound treats a 5xx or an unreadable answer to an invite as
`outcome_unknown`, checked before any re-send. A withdrawal is idempotent, so a lost answer
to it counts as done. The lab already uses the same rule for pushes (06).

Still open: the exact re-invite block after a withdrawal (Omentir says only "for weeks";
the 3-week figure is still a search summary) and LinkedIn's own wording on weekly limits.

## Apply
- **HeyReach / Unipile / n8n invite flows:** don't pause a sender on one
  `cannot_resend_yet`. Mark that **lead** "re-invite blocked" (retry in ~3 weeks, or send by
  email instead). If the invite carried a note, retry once as a bare invite first. Pause the
  sender only on a **429 / `too_many_requests`** or after ~3 different leads fail in 24 h with
  no success in between.
- **On a 429, stop every connect step for that sender until Monday** and alert once. Don't
  let the per-lead retry loop keep hitting LinkedIn (one team logged 836 failed invites in five
  days this way). Messages to existing connections can keep going.
- **If you call Unipile directly** (n8n HTTP Request or its node's any-endpoint op), store
  `specifics.usage_threshold` from each invite answer on the sender row. At ≥ 90, lower that
  sender's daily invite cap for the rest of the week, before LinkedIn starts refusing.
- **Notes on free sender accounts:** keep AI-written connection notes ≤ 200 characters and cut
  at a full sentence in a Clay formula / n8n Code node. A longer note makes the whole invite fail.

## Lab impact
- 06 `InviteLedger` (`record_limit_error`, docstring "A limit error is about the sender, not
  the lead") reads a single `422 cannot_resend_yet` as **sender full**, the exact failure
  Omentir logged. Change it: `cannot_resend_yet` / `already_invited_recently` → that profile
  is re-invite-blocked (same `reinvite_block_days` as a withdrawal); 429 `too_many_requests`
  on a connect → sender full until the next week boundary; N distinct-lead
  `cannot_resend_yet` within 24 h with no success → sender full (evidence kept); a noted
  invite failing with `too_many_characters` or `cannot_resend_yet` → one bare retry.
- 06: record `usage_threshold` per sender from the invite answer, and treat ≥ 90 as "near
  limit" in sender assignment.
- 06 / 05: connection-note length gate (≤ 200 characters on free senders) before push.

## Sources
- https://raw.githubusercontent.com/vanshyadav1408/Omentir/main/src/lib/server/outreach-rules.ts (cannot_resend_yet three-cases comment, 429 weekly cap, 836 / 353 failed invites, 200-char notes). Opened 2026-12-21.
- https://raw.githubusercontent.com/vanshyadav1408/Omentir/main/src/lib/server/linkedin-errors.ts (`type` / `detail` parsing). Opened 2026-12-21.
- https://raw.githubusercontent.com/xyluxx/openoutbound/main/src/providers/linkedin/unipile-client.ts (RFC 7807 slugs, 24 h backoff, outcome_unknown). Opened 2026-12-21.
- https://raw.githubusercontent.com/D4umak/linkedin-outreach-mcp/main/src/heylead/scheduler/executors.py (422 sub-types, cannot_resend_yet = already invited). Opened 2026-12-21.
- https://raw.githubusercontent.com/teslashibe/linkedin-go/main/provider_rejection.go (Voyager invite codes). Opened 2026-12-21.
- https://registry.npmjs.org/@unipile/sdk/-/sdk-2.82.0.tgz (dist/types.gen.d.ts, `CreateRelationRequestResponses.specifics.usage_threshold`; compared with sdk-2.66.0.tgz). Opened 2026-12-21.
- GitHub code search `cannot_resend_yet` (94 results). Run 2026-12-21.
- https://www.heyreach.io/blog/blacklist-is-live (search summary, not opened: proxy 403). Blacklist exclusion applies when leads enter a campaign; it does not say whether running leads are stopped.
- Not reachable 2026-12-21: docs.heyreach.io, www.heyreach.io, help.heyreach.io, www.linkedin.com, developer.unipile.com, expandi.io, help.expandi.io, aimfox.com, waalaxy.com, helpcenter.smartlead.ai.
