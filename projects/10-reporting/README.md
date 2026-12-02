# 10 · Reporting that reconciles

**The pain:** dashboard numbers nobody trusts. "Replies this week ÷ sent this week" mixes
replies to mail sent a month ago with sends that have had no time to get one; the same reply
arrives by webhook and by stats pull and is counted twice; Instantly's "meetings booked" is
the number of leads someone tagged `meeting_booked`, not calendar events; and a meeting in
the CRM is credited to whichever campaign the person who builds the sheet remembers.

Status: **0.0.3** (in progress, 2026-12-02) — library + CLI with offline tests only.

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
- Group by any of `segment`, `signal`, `campaign`.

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

## Run it

```bash
python -m pip install -e ".[dev]"
python -m pytest -q
```

## Limits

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
- Maturity window is a fixed number of days, not learned from how late replies really arrive.
