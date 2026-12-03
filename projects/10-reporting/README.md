# 10 · Reporting that reconciles

**The pain:** dashboard numbers nobody trusts. "Replies this week ÷ sent this week" mixes
replies to mail sent a month ago with sends that have had no time to get one; the same reply
arrives by webhook and by stats pull and is counted twice; Instantly's "meetings booked" is
the number of leads someone tagged `meeting_booked`, not calendar events; and a meeting in
the CRM is credited to whichever campaign the person who builds the sheet remembers.

Status: **v0.1.0** (2026-12-03) — library, CLI, FastAPI service and a weekly n8n workflow;
offline tests only (no live n8n, Postgres or vendor API).

## What exists

```
raw events (sequencer webhooks, stats pulls, CRM meetings / deals)
   --parse_event--> Event (kind, source + event_id, lead_key = e-mail, tz-aware `at`)
   --EventLog-----> dedupe by (source, event_id): redelivery = duplicate,
                    same id + different payload = conflict (first kept, reported)
   --build_lead_table--> one LeadRow per (lead, campaign)
   --funnel(as_of, by, tz, grain)--> one FunnelRow per first-send cohort x group
events + VendorAggregate --reconcile--> one line per metric: match / within_tolerance /
                                        mismatch / not_comparable, + CRM meetings as info
```

- **Vocabulary.** `sent`, `bounce` (`hard` / `soft` / `unknown`), `reply` (`human` / `auto`
  / `unknown` — only `human` is a reply), `positive`, `meeting` (`meeting_source` `crm` or
  `label`; outcome `scheduled / completed / rescheduled / no_show / canceled / unknown`),
  `deal` (`open / won / lost`). Naive timestamps, non-e-mail lead keys (`"Unknown"`) and
  sends without a campaign are refused, not guessed.
- **Rows, not event counts.** A lead's first send, first human reply, first positive,
  first CRM meeting, first label meeting and first won deal; two reports of the same reply
  under different ids are still one replied lead.
- **Delivered** = sent and not hard-bounced; soft / unknown bounces are counted, not removed.
- **Meetings:** a CRM meeting object is the record (`canceled` is not a booking,
  `completed` is held); a sequencer label (Instantly `interest_status` 2 / 3 / −4 via
  `instantly_interest_event`) is kept in its own column. `hubspot_meeting_outcome` maps the
  standard `hs_meeting_outcome` values; custom portal values must be mapped explicitly, a
  null or unmapped value is `unknown`, never `scheduled`.
- **Attribution.** CRM meetings and deals carry no campaign: they go to the campaign whose
  first send to that lead is the latest at or before the event. A meeting before any send is
  returned in `unattributed`, not credited to outreach.
- **Anomalies** are kept on the row: an event before the first send (not counted), an
  event for a campaign with no send, a human reply from a hard-bounced lead.
- Missing segment / signal is `Unknown`, never dropped.

### Send-cohort funnel (`funnel`)

- A lead belongs to the ISO week (or month) of its **first send**, in one IANA timezone
  (`tz`); a reply, meeting or deal that arrives weeks later is credited to that cohort.
- Every rate is a `Rate(numerator, denominator, numerator_label, denominator_label)`:
  `hard_bounce_rate` (/ sent), `reply_rate`, `positive_rate`, `crm_meeting_rate`,
  `label_meeting_rate` (/ delivered = sent − hard bounces, numerators counted among delivered
  leads only), `held_rate` and `win_rate` (/ leads with a CRM meeting). A zero denominator
  gives `None`, never 0. There is no "total meetings": CRM and label meetings stay apart.
- `as_of` makes a report reproducible: later facts are ignored. Cohorts whose end +
  `maturity_days` (default 14) is after `as_of` are `mature: false` — still rising.
- Group by any of `segment`, `signal`, `campaign`, `variant`.

### A/B (A/Z) significance (`ab_test`)

"Variant B has the higher reply rate" is only a result if B would still win with more
data. `ab_test(table, as_of=..., metric="reply_rate", campaign=..., arms=..., control=...)`:

- The **arm** of a lead is the `variant` of its first send in the campaign (a `sent` event
  may carry `variant`; Instantly webhooks carry `step` and `variant`). No variant → `Unknown`,
  in no arm, counted in `unknown_variant`.
- **Same time to reply:** only leads first sent at least `maturity_days` (14) before
  `as_of`; younger leads are listed per arm as `immature_excluded`, not counted as silent.
- Metrics: `reply_rate`, `positive_rate`, `crm_meeting_rate` (over delivered) and
  `hard_bounce_rate` (over sent). Sequencer meeting labels are not a test metric.
- Test: two-sided two-proportion z-test with the pooled proportion (statsmodels'
  `proportions_ztest` default; the tests pin p-values computed with it), plus an unpooled
  confidence interval for the difference.
- Verdicts: `insufficient_sample` (an arm under `min_per_arm`, default 100 delivered),
  `too_few_events` (fewer than `min_expected` = 5 expected replies or non-replies per arm,
  where the normal approximation fails), `significant` (names the higher arm) or
  `no_difference_detected`. No p-value is given when the sample is too small.
- **Many variants:** every arm is tested against the control at alpha / (k − 1)
  (Bonferroni), so 26 A/Z variants do not produce a lucky winner.
- Warnings: arms sent in non-overlapping windows (the test also measures the week),
  leads without a variant, variants pooled across campaigns.

### Cost per meeting (`cost_per_meeting`)

`cost_per_meeting(table, spend_lines, start=, end=, as_of=, tz=, campaign=)` returns a figure
only when every cost is accounted for:

- Each spend line needs `source` (invoice id, billing export, sheet row), `item`, `amount`,
  a three-letter `currency` and a `start` / `end` period (inclusive dates); optional
  `campaign`. A line missing any of them makes the status `incomplete_spend` and the value
  `None` — dropping an unknown cost would only make the number look better.
- A line that straddles the window (an annual licence in a monthly report) is refused, not
  prorated by a guess; lines fully outside are listed as excluded. Mixed currencies give
  `mixed_currency` and no value.
- For one campaign, shared lines (no `campaign`) are excluded and listed, with a warning
  that the figure is direct cost only.
- Denominator: **CRM meetings** booked by delivered leads *first sent in the window*,
  counted up to `as_of` (also per held meeting). Sequencer meeting labels are shown as
  `label_meetings_info` with a warning when they disagree, never divided by. Zero meetings
  is `no_meetings`, not 0. A window younger than end + `maturity_days` is `mature: false`.
- Money is `Decimal`, output as strings rounded to cents.

### Reconciliation with vendor aggregates (`reconcile`)

The vendor's dashboard checks the event pipeline; it is not the report. A
`VendorAggregate(vendor, campaign, attribution, start, end, tz, pulled_at, metrics,
reply_counting)` is recounted from the raw events **under the vendor's own attribution**:

- `event_date` — each fact on its own local date (Smartlead's default analytics routes,
  all of Instantly's analytics). The basis line says these are workload numbers, not rates.
- `sent_time` — leads first mailed in the window, every later fact up to `pulled_at`
  credited to them (Smartlead's `…-by-sent-time` routes). An Instantly aggregate claiming
  `sent_time` is refused: Instantly has no such variant.
- Window dates are local to `tz` (pass the same zone the vendor got); facts after
  `pulled_at` are not counted.
- `reply_counting` `unique_leads` / `messages` / `unknown`; unknown (Smartlead's
  `reply_count` does not say) gives `not_comparable` with both lab readings in the note.
- `tolerance` defaults to 0 — every difference is visible unless the caller allows one.
- CRM meetings are reported beside the vendor's label meetings as `info`, never matched.

CLI on the synthetic demo (21 events, a redelivered webhook, the same reply from a webhook
and a stats pull, a late reply, a CRM meeting before any send):

```bash
python -m reporting examples/demo-events.jsonl --attributes examples/demo-leads.json \
    --as-of 2026-12-02T00:00:00+00:00 --by segment --tz Europe/Amsterdam
```

Output is JSON with the funnel rows plus an `ingest` block (duplicates, conflicts,
rejected events with reasons, unattributed CRM events); exit code 1 when any event was
rejected or conflicted.

### Service and weekly workflow (`/v1/report`, `n8n/weekly-report.json`)

`POST /v1/report` (bearer token; `app_from_env`, e.g. `uvicorn --factory reporting.api:app_from_env` — uvicorn
is not a dependency — refuses to
start without `REPORTING_API_TOKEN`, because the body holds every lead's e-mail) takes
`{as_of, events, attributes?, tz, grain, by, maturity_days, aggregates?, tolerance, spend?,
ab_tests?}` and returns `{ok, alerts, text, funnel, reconciliations, cost, ab_tests, ingest}`.

- **200** whenever a report was computed. `ok: false` while any alert stands: events
  rejected by validation or redelivered with another payload, a vendor `mismatch`, a cost
  that could not be computed. A malformed webhook is an alert, never a 422 that would hide
  the week's report.
- **422** for a parameter fault (unknown timezone, naive `as_of`, unknown group field, a
  malformed aggregate or A/B spec); **401** for a missing / wrong token.

`n8n/weekly-report.json`: Monday 07:00 in the workflow's timezone (Settings → Timezone, set
to the report `tz`; the Schedule Trigger uses it, not the server's) → Config (`as_of` =
local midnight today, cost window = last full month) → Postgres `outbound_events` and
`spend_lines`, each **Execute Once** with query parameters (`$1`, `$2`) → a Code node builds
one request → HTTP Request (`fullResponse` + `neverError`, no retry) → IF HTTP 200 → IF
`ok`: post the text to the report hook, or send it to the alert hook as "needs review"; a
non-200 is a Stop and Error for the Error Workflow (09 `error-alert`). The spend query
returns lines that *straddle* the month too, so the service refuses them and the report
alerts instead of the query hiding them. The Code node's JavaScript is run under Node.js in
the tests against the demo events.

## Run it

```bash
python -m pip install -e ".[dev]"
python -m pytest -q
```

## Limits

- The n8n workflow is structure-tested and its Code node run under Node.js; it was never
  imported into a live n8n, and the `outbound_events` / `spend_lines` tables are a
  suggested schema, not shipped migrations. Node parameters follow the n8n source on GitHub
  (Schedule Trigger 1.2, Postgres 2.5 `executeQuery` + `queryReplacement`).
- Offline only: no vendor adapter calls Smartlead, Instantly or HubSpot yet; event shapes
  follow the R7 research note (vendor CLIs / n8n nodes read from npm; vendor doc sites were
  unreachable from the run environment).
- HubSpot's standard outcome values come from a search summary of the meetings API guide
  (developers.hubspot.com unreachable, 2026-12-02); the no-show spelling `NO_SHOW` is an
  assumption, so any other spelling falls to `unknown` until mapped.
- No adapter yet turns a Smartlead / Instantly analytics response into a `VendorAggregate`;
  field names (`reply_count` vs `reply_count_unique` / `unique_replies`) disagree between
  sources (R7), so the mapping waits for a confirmed response shape.
- Attribution is last-touch by first send; no multi-touch model.
- A/B testing is a fixed-horizon test read once at `as_of`; re-reading it every day and
  stopping at the first `significant` (peeking) inflates false winners. No sequential test.
- Variant names come from the event; vendor variant ids (Instantly `variant` index,
  Smartlead variant labels) are not mapped yet.
- Maturity window is a fixed number of days, not learned from how late replies really arrive.
