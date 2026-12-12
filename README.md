# marketing-automation-lab

A public GTM-engineering lab: production-style building blocks for signal-based
B2B outbound — source → enrich → qualify → personalise → send → handle replies →
CRM → report — as small, tested services glued together with n8n. Focus and
rules: [`.agent/FOCUS.md`](.agent/FOCUS.md).

## How this repo is built (read this first)

This is an **AI-assisted lab by [Lunaris Tech](https://lunaris.tech)**.

- Most code here is written by an AI coding agent (Claude) that runs on a
  daily schedule, directed and reviewed by Bohdan Khokhlov (Lunaris Tech).
- Each run reads [`ROADMAP.md`](ROADMAP.md) and
  [`.agent/state.json`](.agent/state.json), researches current information
  (API changes, mailbox-provider rules, n8n releases), then makes 0–4 small
  commits — each one tested. A run with nothing worthwhile to add makes no
  commits. The agent's rules are in [`.agent/RUN_PROTOCOL.md`](.agent/RUN_PROTOCOL.md).
- Commit dates are real; history is not backfilled.
- There is no client code or client data here. Examples use fictional
  companies on `.example` domains.
- Things that have not been verified against a live system (a real n8n
  instance, a real CRM, a real ESP) are labelled as such in each README.

## Projects

| # | Project | Status | What it does |
|---|---|---|---|
| 01 | [icp-scoring](projects/01-icp-scoring) | ✅ v0.1 | Explainable ICP fit + time-decayed engagement → tier + next action. FastAPI, CSV CLI, n8n workflow. |
| 02 | [deliverability-preflight](projects/02-deliverability-preflight) | ✅ v0.1 | SPF lookup budget, DMARC (DMARCbis tree walk, t/np/p=none fallback) + alignment with a selectable org-domain rule (last-two / PSL / tree walk), DKIM keys + DKIM-Signature headers, RFC 8058 one-click unsubscribe, content lint, complaint guardrail → one `pass`/`review`/`block` verdict; sending-capacity & warmup planner and today's batch per mailbox. FastAPI (`/v1/preflight`, `/v1/capacity`, `/v1/schedule`) + two n8n workflows; offline DNS fake + optional live dnspython adapter. |
| 03 | [signal-engine](projects/03-signal-engine) | ✅ v0.1 | Evidence-backed signal events (`found` needs a non-homepage source URL + evidence; `not_found_in_sample` / `unknown` separate), cross-source dedupe with provenance, Tier 1–3 / Hold / Review computed over whole date intervals with a short best signal and reason, headcount growth from raw monthly counts, one engagement event per real signal for 01. FastAPI (`/v1/signals/prioritise`), n8n workflow (Switch on tier; Review never reaches the sequencer), synthetic dataset. |
| 04 | [enrichment-verification](projects/04-enrichment-verification) | ✅ v0.1 | Waterfall enrichment: provider interface with offline fakes, explicit run condition, first accepted answer wins with `answered_by` and a per-attempt log, placeholders (`"Unknown"`) and `.example` fixtures never reach a paid provider; per-record credit budget checked against each provider's `max_cost`, result cache (same lookup never paid twice), timeouts kept as `outcome_unknown`; input-mapping preflight before any call and coverage/cost reports where every ratio names its denominator; email status ladder found → checked → verified / invalid from dated, per-address checks (ZeroBounce / NeverBounce results mapped); email precheck without SMTP probing (syntax, null / implicit MX, disposable, role, known catch-all → risk score), never `valid` on its own; contact dedupe LinkedIn → email → name + company into one person record with per-field provenance and an identity check; Apollo People Match adapter (old-employer matches rejected, bad key stops the run) and bulk match (10 per call, answers used only when they align to the request, faults kept per record); Clay table adapter (push a row with a correlation ref, take the HTTP API column's callback, unknown refs refused, 50,000-submission webhook cap checked before the POST, pending rows reviewed, never re-pushed); one-pass batch pipeline dedupe → waterfall → precheck → ladder → one action per person (`send` / `verify` / `review` / `suppress` / `no_email`) behind a FastAPI batch endpoint; offline demo dataset and an n8n workflow that routes each person on its action (only `send` reaches the sequencer, no retry on the billable call). |
| 06 | [sequencer-sync](projects/06-sequencer-sync) | v0.1.0 ✅ | Push planning before any HTTP call: campaign resolved by explicit name (missing / duplicate → error), global suppression kept apart from campaign dedupe, required `dedupe_scope` mapped onto Smartlead / Instantly / lemlist flags (requested vs effective scope reported), person-key idempotency log (reserve → commit), 429-only retries with 5xx / timeouts kept `outcome_unknown`, paged member read-back (all pages or an error) → reconcile → sent / added / skipped by vendor; HeyReach pushes keyed by LinkedIn profile URL with a sender per lead; stdlib HTTP transport that never follows redirects, SQLite push log, FastAPI `/v1/push` + `/v1/reconcile`, n8n workflow, offline demo. |
| 08 | [crm-sync](projects/08-crm-sync) | v0.1.0 ✅ | HubSpot contacts batch upsert planned per person key (≤ 100 inputs, trace id per row, blank / placeholder values never sent, fixtures and duplicate keys skipped), the 200 / 207 response split into one created / updated / failed outcome per row, an executor that re-sends only retryable rows under one rate budget per portal, a stdlib HTTP transport that never follows redirects, and Attio assert (one idempotent PUT per person) that refuses to overwrite multiselect attributes the sync does not own, and Pipedrive cached search → update / create under one writer lock with no blind re-create, and merge webhooks (HubSpot / Attio / Pipedrive) that re-point stored CRM ids in one shared id map, behind fail-closed webhook origin checks (HubSpot v3 HMAC, Attio HMAC, Pipedrive Basic), all behind one `write(rows, crm=…)` that stores landed ids where merge events look, served by FastAPI (`/v1/write`, signed `/v1/webhooks/{crm}` with HubSpot eventId dedupe), an n8n workflow that routes every row on its outcome (landed / skipped / retry once / DLQ) and an offline demo with fake HubSpot, Attio and Pipedrive (local-server / fake tested; never run against a live CRM). |
| 07 | [reply-routing](projects/07-reply-routing) | v0.1.0 ✅ | Webhook intake (Smartlead / Instantly / lemlist auth, event keys, stale cut-off, SQLite dedupe; HeyReach / Aimfox LinkedIn envelope with content keys), deterministic reply classes (DSN bounce hard / soft / unknown, left-company auto-replies → referral, out of office with return date, unsubscribe in the person's own text, wrong person, thanks-only), a schema-validated LLM intent stage (interested / question / objection / not interested; verbatim-quote check, one repair call, refusal / truncation / low confidence → human review; fake client only) routing that stops or pauses the same person on email **and** LinkedIn, and a 30-case labelled eval set whose scorer reports critical misses (unsubscribe / bounce / wrong person) and false hot leads apart from accuracy, behind a CI-able gate (LLM answers replayed, not a live model), served by FastAPI (retry-aware status codes: 401 rejected, 503 released for resend, 200 decided; `needs_body` filled once) and an n8n workflow that answers the sender with that status first, then routes every outcome and action kind (fallback → alert) — checked structurally and replayed offline against 11 synthetic deliveries, never imported into a live n8n. |
| 09 | [n8n-reliability](projects/09-n8n-reliability) | v0.1.0 ✅ | Per-item retries for n8n loops (`Retry-After`, capped backoff, creates never re-sent blind → `unknown`), dedupe keys claimed before a push and committed only after a 2xx, a shared rate budget per vendor account across executions and workers, one dead-letter row per key with a replay that hands back only safe rows (a push that lands closes it), masked and folded error-workflow alerts, and a watchdog for schedules that stop without an error. FastAPI service + four n8n workflows (retry loop, DLQ replay, error alert, watchdog) + offline end-to-end demo (`python -m reliability.demo`); replayed offline, never imported into a live n8n. |
| 05 | [ai-personalization](projects/05-ai-personalization) | v0.1.0 | First lines that cannot ship an unsupported claim: strict-output schema + parser (refusal / truncation → review), citation guard over dated, non-homepage evidence (no evidence → segment line, no model call), deterministic QA incl. explicit campaign geography, prompt ↔ schema contract, generator → reviewer with numbers checked in code, 20-case eval set + gate. FastAPI `/v1/first-line` and an n8n batch workflow whose gate stops the whole batch on a config fault before any write; offline tests with a fake LLM. |
| 10 | [reporting](projects/10-reporting) | v0.1.0 | Funnel from raw per-lead events on the first-send cohort: every rate names numerator and denominator (delivered = sent − hard bounces, human replies only), CRM meetings and sequencer labels kept apart, CRM meetings / deals attributed to the latest prior send; reconciliation against a vendor aggregate under its own attribution (event-date vs sent-time); A/B significance on mature leads only (pooled z-test, min sample, Bonferroni over A/Z arms); cost per CRM meeting that refuses spend without a period or source. FastAPI `/v1/report` (alerts, not 422, for bad events) and a weekly n8n workflow that posts the report only when it has no alerts; offline tests. |
| 11–13 | see [ROADMAP.md](ROADMAP.md) | planned | end-to-end, calibration, GTM MCP server |
| 14 | [calls-ai-voice](projects/14-calls-ai-voice) | 0.0.10 | Call tasks beside the sequence, never in front of it: engagement (interested / question reply, opens or clicks in a window, high-intent page visit) opens one CALL task per lead with its evidence; stops cancel it; no phone / owner / DNC is skipped with a reason; CALL → Callback (attempt cap) → Done with a closed outcome set and a stop / continue hint for the sequence. Each rep's dialer queue (Aircall Power Dialer shape) is diffed against open tasks with an own phone → lead map: added once and only inside a calling window in the lead's local time (explicit zone or a one-offset country code; +1 and other multi-zone codes held, never guessed), removed on close / callback / reassignment / end of window, shared switchboard numbers held for review, hand-added entries never deleted. Tasks, seen events, stops and the phone map persist in one SQLite file, one locked transaction per unit of work. FastAPI for events, task actions and plan → commit queue sync; Aircall call tags mapped onto outcomes (body-token check, dedupe, unmatched / late / needs-review reported, a call by anyone but the task's rep never closes it); an Aircall Power Dialer client runs the sync tick (no map row for an add that failed, a 5xx add never re-sent but adopted next tick, 429 / pacing handled); a stdlib transport (no redirects, timed-out adds stay unknown, no credentials in errors) and a `calls-sync-queues` CLI run one tick from env with a JSON report and alerting exit codes; the same tick behind an authenticated API route, one tick at a time per database (flock; the second gets 409 / exit 3), driven by an n8n 5-minute schedule that alerts with counts only and pings 09's watchdog. AI voice-agent calls go through one dispatcher that checks task state, stops, DNC and calling hours before any create, uses its own idempotency key per attempt and never redials an unknown outcome blind; Aircall AI Voice Agent is the first provider (202 queued, 409 already queued). Offline and local-HTTP tests. |

## Conventions

- Python 3.11+, FastAPI + Pydantic v2, pytest, ruff (config in `ruff.toml`).
- One folder per project under `projects/NN-name/`, each installable on its own
  (`pip install -e ".[dev]"`) with its own `README.md` and `tests/`.
- n8n workflows live in `projects/*/n8n/*.json` and are structure-checked in CI.
- External APIs (LLMs, enrichment vendors, CRMs) are behind interfaces with
  offline fakes, so the whole test suite runs without keys or network.

## CI

[`.github/workflows/ci.yml`](.github/workflows/ci.yml): ruff, repo checks
([`scripts/check_repo.py`](scripts/check_repo.py): project layout, agent
state, n8n JSON), then pytest for every project on Python 3.11 and 3.13.

## Run locally

```bash
pip install ruff && ruff check . && python scripts/check_repo.py
cd projects/01-icp-scoring && pip install -e ".[dev]" && pytest -q
cd ../02-deliverability-preflight && pip install -e ".[dev]" && pytest -q
```
