"""FastAPI service over `CallStore`: engagement in, call tasks and dialer-queue plans out.

    from calls.api import create_app
    app = create_app(CallStore("calls.db"), api_token="...")
    # or `uvicorn --factory calls.api:app_from_env` (CALLS_DB_PATH, CALLS_API_TOKEN)

``POST /v1/calls/events``                   batch of {event, lead} -> one decision per item
``GET  /v1/calls/tasks``                    tasks, filtered by ``state`` / ``rep_id`` / ``lead_id``
``GET  /v1/calls/tasks/{task_id}``          one task
``POST /v1/calls/tasks/{task_id}/outcome``  {outcome, at} -> task + sequence hint
``POST /v1/calls/tasks/{task_id}/callback`` {at, callback_at}
``POST /v1/calls/tasks/{task_id}/reassign`` {rep_id, at}
``POST /v1/calls/queue/plan``               {as_of, queues} -> due callbacks released, plan
``POST /v1/calls/queue/commit``             {rows} -> phone-map rows written (after the dialer
                                            calls succeeded)
``POST /v1/calls/queue/sync``               {as_of?} -> one Aircall Power Dialer tick (read ->
                                            plan -> apply -> commit) as `calls-sync-queues`
                                            runs it; 409 while another tick runs
``POST /v1/calls/voice/dispatch``         {as_of?, limit?, contexts?} -> one AI-voice tick over the
                                            voice rep's CALL tasks (`calls.voice_batch`)
``PUT  /v1/calls/consent/{lead_id}``        {phone, basis, evidence, captured_at, source} ->
                                            the lead's AI-voice consent record (409 when
                                            older than the stored one or than a withdrawal)
``POST /v1/calls/consent/{lead_id}/withdraw`` {evidence, at?} -> withdrawal kept on the record
``GET  /v1/calls/consent/{lead_id}``        the stored record (404 none)
``GET  /v1/calls/voice/attempts``           the attempt ledger, ``state`` filter (e.g.
                                            ``outcome_unknown``: what a person must check)
``POST /v1/calls/voice/attempts/{key}/resolve``  {resolution: not_placed | adopt, note,
                                            call_id?, provider_status?} -> a person's answer for
                                            an ``outcome_unknown`` attempt (no SQL needed)
``POST /v1/calls/aircall/webhook``          Aircall `call.tagged` / `call.ended` -> outcome;
                                            `ai_voice_agent.*` -> voice
                                            attempt + task (`calls.voice_intake`)
                                            (body `token`, not the bearer token)
``POST /v1/calls/aircall/deferred/replay``  AI-voice events parked during a claimed send
                                            -> applied (also run after each voice tick)
``GET  /v1/calls/holds``                    stored e-mail holds, ``state`` / ``task_id`` filter
``GET  /v1/calls/holds/outbox``             queued vendor requests, ``state`` filter
                                            (``failed`` = review list)
``POST /v1/calls/holds/expire``             {as_of?} -> lapsed leases released, resumes queued
``POST /v1/calls/holds/outbox/claim``       {limit?} -> requests for the relay to send
                                            (oldest pending per lead, claimed)
``POST /v1/calls/holds/outbox/{id}/result`` {result: sent | retry | failed, error?} or
                                            {status_code: int | null, error?} classified
                                            by the service (2xx sent; null / 408 / 425 /
                                            429 / 5xx retry; other 4xx failed)
``GET  /v1/calls/holds/reconcile/smartlead/campaigns`` -> campaigns with Smartlead holds
                                            (held, or ended in ?ended_within_days=30)
``POST /v1/calls/holds/reconcile/smartlead`` {campaign_id, pages, apply?} -> resume /
                                            missing / foreign (complete reads only)
``GET  /v1/calls/holds/reconcile/lemlist/campaigns`` -> the same for lemlist holds
``POST /v1/calls/holds/reconcile/lemlist``  {campaign_id, pages, apply?} -> the same, from
                                            lemlist's `GET /campaigns/{id}/leads/` pages
``GET  /healthz``

E-mail holds are off unless the app gets a ``HoldPlanner`` (``CALLS_HOLD_CAMPAIGNS``). Then an
events item may carry ``sequence`` {vendor, campaign_id, lead_id}: a created / appended task
holds that campaign's next e-mail, and an outcome (the outcome route, an Aircall tag that
closes the task, or an AI-voice end reason / summary answer that closes or stops it) or a
stop fact ends the hold — each in the
same transaction as the task change, with the vendor request queued in the outbox for a
relay (n8n) to send through the sequencer's API. Hold routes answer 503 when holds are off.

Status codes, chosen for n8n's HTTP Request node:

- 200 when the request was processed — a batch with rejected items is still a 200 and lists
  them in ``rejected`` (one malformed webhook must not block the rest of the batch);
- 404 unknown task or voice attempt; 409 a state change the task does not allow (e.g. an
  outcome on a cancelled task — the lead unsubscribed while the rep was dialling), a
  queue-sync tick while another one holds the tick lock (nothing was read or called), or a
  resolution for a voice attempt that already has an answer or is being sent right now;
- 503 the queue sync or the voice dispatch is not configured, or the Aircall intake has no
  webhook token (with a token, every authenticated webhook is a 200); 422 a request that
  cannot be processed as sent (unknown outcome, naive time, callback in the past);
- 401 missing or wrong bearer token.

Every write runs inside one `CallStore` transaction, so a request that fails changes nothing.

The queue sync is two calls on purpose: ``plan`` says what to add and remove at the dialer;
the workflow makes those calls and posts the map rows only for the reps whose add succeeded
to ``commit``. A row is written only if it still matches its task's lead and phone.
"""

from __future__ import annotations

import hmac
import json
import os
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

from . import __version__, lemlist_paused, smartlead_paused
from .aircall import AircallQueueClient, Transport
from .aircall_voice import AircallVoiceProvider
from .aircall_webhooks import ExpectedWebhook, check_webhooks
from .cli import ConfigError, SyncConfig, config_from_env, run_tick
from .consent import BASES, MAX_EVIDENCE, ConsentConflict, ConsentPolicy, ConsentRecord
from .dispositions import PayloadError, TagMap, apply_disposition, parse_aircall, verify_token
from .hold import (
    HoldAction,
    HoldBook,
    HoldPlanner,
    OutboxItem,
    SequenceRef,
    end_task_holds,
    relay_result,
)
from .hours import CallingHours
from .phone import normalise_phone
from .queue import MapRow, QueueEntry, QueuePlan, plan_queue_sync
from .smartlead_paused import IncompletePausedRead, campaigns_to_read
from .store import HOLD_RESULTS, CallStore, task_to_doc
from .tasks import CallTask, EngagementEvent, Lead, TransitionError
from .ticklock import TickBusy
from .transport import UrllibTransport
from .voice import ATTEMPT_STATES, RESOLUTIONS, ResolveConflict, VoiceDispatcher
from .voice_batch import DEFAULT_LIMIT, MAX_LIMIT, attempt_json, dispatch_due
from .voice_intake import EndReasonMap, SummaryMap, parse_ai_voice

MAX_ITEMS = 1_000
MAX_QUEUE_ENTRIES = 5_000


class EventIn(BaseModel):
    source: str
    event_id: str
    lead_id: str
    kind: str
    at: datetime
    campaign: str | None = None
    reply_class: str | None = None
    url: str | None = None


class LeadIn(BaseModel):
    lead_id: str
    phone: str | None = None
    owner_rep: str | None = None
    do_not_call: bool = False
    timezone: str | None = None


class SequenceIn(BaseModel):
    """The lead as the sequencer knows it, for an e-mail hold (ids never guessed)."""

    vendor: str
    campaign_id: str = Field(min_length=1, max_length=200)
    lead_id: str = Field(min_length=1, max_length=200)


class ItemIn(BaseModel):
    event: EventIn
    lead: LeadIn
    sequence: SequenceIn | None = None


class HoldExpireRequest(BaseModel):
    as_of: datetime | None = None  # default: the server's clock


class HoldClaimRequest(BaseModel):
    limit: int = Field(default=50, ge=1, le=500)  # claims always use the server's clock


class HoldResultIn(BaseModel):
    """Either the relay's own verdict (`result`) or the vendor's HTTP status (`status_code`,
    `null` = no answer) for the service to classify with `calls.hold.relay_result`."""

    result: str | None = None
    status_code: int | None = Field(default=None, ge=100, le=599)
    error: str | None = Field(default=None, max_length=500)  # status code + vendor message


class PausedPageIn(BaseModel):
    offset: int = Field(ge=0)  # the offset this page was requested at
    body: Any  # the page body as received (Smartlead {total_leads, data}, lemlist a list)


class PausedReconcileIn(BaseModel):
    """Every paused-leads page of one campaign (Smartlead or lemlist, per route)."""

    campaign_id: str = Field(min_length=1, max_length=64)
    pages: list[PausedPageIn] = Field(min_length=1, max_length=500)
    apply: bool = False  # false = report only; true = queue the resumes in the outbox
    as_of: datetime | None = None  # default: the server's clock


class EventsRequest(BaseModel):
    items: list[ItemIn] = Field(max_length=MAX_ITEMS)


class OutcomeIn(BaseModel):
    outcome: str
    at: datetime


class CallbackIn(BaseModel):
    at: datetime
    callback_at: datetime


class ReassignIn(BaseModel):
    rep_id: str = Field(min_length=1)
    at: datetime


class QueueEntryIn(BaseModel):
    """One Power Dialer entry as the dialer lists it (`id`, `number`, `called`, `created_at`)."""

    id: int
    number: str
    called: bool = False
    created_at: datetime


class PlanRequest(BaseModel):
    as_of: datetime
    queues: dict[str, list[QueueEntryIn]] = Field(max_length=500)


class MapRowIn(BaseModel):
    phone: str
    lead_id: str
    task_id: str
    rep_id: str
    queued_at: datetime


class SyncRequest(BaseModel):
    as_of: datetime | None = None  # default: the server's clock, not the caller's


class WebhookCheckIn(BaseModel):
    apply: bool = False  # false = report only; true = re-enable a disabled intake hook


class VoiceDispatchRequest(BaseModel):
    as_of: datetime | None = None  # default: the server's clock
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
    contexts: dict[str, dict[str, str]] = Field(default_factory=dict, max_length=MAX_ITEMS)


class ConsentIn(BaseModel):
    phone: str = Field(min_length=1, max_length=40)
    basis: str
    evidence: str = Field(min_length=1, max_length=MAX_EVIDENCE)
    captured_at: datetime
    source: str = Field(min_length=1, max_length=100)


class WithdrawIn(BaseModel):
    evidence: str = Field(min_length=1, max_length=MAX_EVIDENCE)
    at: datetime | None = None  # default: the server's clock


def consent_json(record: ConsentRecord) -> dict[str, Any]:
    return {
        "lead_id": record.lead_id,
        "phone": record.phone,
        "basis": record.basis,
        "evidence": record.evidence,
        "captured_at": record.captured_at.isoformat(),
        "source": record.source,
        "withdrawn_at": record.withdrawn_at.isoformat() if record.withdrawn_at else None,
        "withdrawal_evidence": record.withdrawal_evidence,
    }


class ResolveRequest(BaseModel):
    resolution: str
    note: str = Field(min_length=1, max_length=500)  # who checked the provider, what they saw
    call_id: str | None = Field(default=None, max_length=200)
    provider_status: str | None = Field(default=None, max_length=50)


class CommitRequest(BaseModel):
    rows: list[MapRowIn] = Field(max_length=MAX_ITEMS)


def task_json(task: CallTask) -> dict[str, Any]:
    return json.loads(task_to_doc(task))


def plan_json(plan: QueuePlan) -> dict[str, Any]:
    return {
        "add": plan.add,
        "remove": [
            {"rep_id": r.rep_id, "entry_id": r.entry_id, "phone": r.phone, "reason": r.reason}
            for r in plan.remove
        ],
        "map_upserts": [
            {
                "phone": phone,
                "lead_id": row.lead_id,
                "task_id": row.task_id,
                "rep_id": row.rep_id,
                "queued_at": row.queued_at.isoformat(),
            }
            for phone, row in sorted(plan.map_upserts.items())
        ],
        "conflicts": plan.conflicts,
        "awaiting_outcome": plan.awaiting_outcome,
        "held": plan.held,
        "foreign": [
            {"rep_id": rep, "entry_id": entry_id, "number": number}
            for rep, entry_id, number in plan.foreign
        ],
        "is_empty": plan.is_empty,
    }


def outbox_json(item: OutboxItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "task_id": item.task_id,
        "kind": item.kind,
        "vendor": item.ref.vendor,
        "campaign_id": item.ref.campaign_id,
        "lead_id": item.ref.lead_id,
        "reason": item.reason,
        "request": item.request,
        "state": item.state,
        "attempts": item.attempts,
        "last_error": item.last_error,
        "created_at": item.created_at.isoformat(),
        "sent_at": item.sent_at.isoformat() if item.sent_at else None,
    }


def _aware(at: datetime, name: str) -> None:
    if at.tzinfo is None or at.utcoffset() is None:
        raise HTTPException(422, f"{name} must carry a timezone offset")


def create_app(
    store: CallStore,
    api_token: str | None = None,
    *,
    aircall_token: str | None = None,
    tag_map: TagMap | None = None,
    sync: SyncConfig | None = None,
    sync_transport: Transport | None = None,
    rep_users: Mapping[str, int] | None = None,
    calling_hours: CallingHours | None = None,
    voice: VoiceDispatcher | None = None,
    voice_rep: str | None = None,
    end_reasons: EndReasonMap | None = None,
    summary_map: SummaryMap | None = None,
    hold_planner: HoldPlanner | None = None,
    webhook_expected: ExpectedWebhook | None = None,
) -> FastAPI:
    if sync is not None and store.path == ":memory:":
        raise ValueError("the queue-sync route needs a database file for its tick lock")
    if (voice is None) != (not voice_rep):
        raise ValueError("voice dispatch needs both a dispatcher and a voice_rep")
    if end_reasons is not None and voice is None:
        raise ValueError("an end-reason map needs AI voice (dispatcher + voice_rep)")
    if summary_map is not None and voice is None:
        raise ValueError("a summary map needs AI voice (dispatcher + voice_rep)")
    if voice_rep and sync is not None:
        if voice_rep in sync.user_ids:
            # the queue sync would put the same tasks in a human dialer queue: rung twice
            raise ValueError(f"voice_rep {voice_rep!r} has an Aircall user id in the queue sync")
        sync = replace(sync, voice_rep=voice_rep)  # the sync tick skips the voice rep
    if webhook_expected is not None and sync is None:
        raise ValueError("the webhook check uses the queue sync's Aircall credentials")
    app = FastAPI(title="14 calls", version=__version__)
    if rep_users is None and sync is not None:
        rep_users = sync.user_ids  # the queue sync's map also checks who tagged the call
    if calling_hours is None and sync is not None:
        calling_hours = sync.hours  # one window for the plan route and the sync tick

    def require_token(authorization: str | None = Header(default=None)) -> None:
        if api_token is None:
            return
        supplied = (authorization or "").removeprefix("Bearer ").encode()
        if not authorization or not hmac.compare_digest(supplied, api_token.encode()):
            raise HTTPException(401, "missing or wrong bearer token")

    auth = [Depends(require_token)]

    @app.post("/v1/calls/events", dependencies=auth)
    def events(req: EventsRequest) -> dict:
        parsed: list[tuple[int, EngagementEvent, Lead, SequenceRef | None]] = []
        rejected = []
        for i, item in enumerate(req.items):
            try:
                event = EngagementEvent(**item.event.model_dump())
                lead = Lead(**item.lead.model_dump())
                if lead.lead_id != event.lead_id:
                    raise ValueError("event and lead disagree on lead_id")
                ref = None if item.sequence is None else SequenceRef(**item.sequence.model_dump())
            except ValueError as exc:
                rejected.append({"index": i, "reason": str(exc)})
                continue
            parsed.append((i, event, lead, ref))
        decisions = []
        with store.engine_and_holds() as (engine, book):
            for i, event, lead, ref in parsed:
                d = engine.ingest(event, lead)
                row: dict[str, Any] = {
                    "index": i,
                    "action": d.action,
                    "lead_id": d.lead_id,
                    "reason": d.reason,
                    "task": None if d.task is None else task_json(d.task),
                }
                if hold_planner is not None and d.task is not None:
                    if d.action == "cancelled":
                        # a stop fact: the sequencer already stopped the lead, no request
                        for hold in book.held_for_task(d.task.task_id):
                            book.apply(
                                hold_planner.on_task_cancelled(hold, event.at),
                                _no_action(hold.ref), d.task.task_id, event.at,
                            )  # fmt: skip
                    elif d.action in ("created", "appended") and ref is not None:
                        hold, action = hold_planner.on_task_open(
                            d.task.task_id, ref, event.at, book.get(ref)
                        )
                        book.apply(hold, action, d.task.task_id, event.at)
                        row["hold"] = {"action": action.kind, "reason": action.reason}
                decisions.append(row)
        counts: dict[str, int] = {}
        for d in decisions:
            counts[d["action"]] = counts.get(d["action"], 0) + 1
        return {"decisions": decisions, "rejected": rejected, "counts": counts}

    @app.get("/v1/calls/tasks", dependencies=auth)
    def list_tasks(
        state: str | None = Query(default=None),
        rep_id: str | None = Query(default=None),
        lead_id: str | None = Query(default=None),
    ) -> dict:
        tasks = [
            task_json(t)
            for t in sorted(store.load_engine().tasks.values(), key=lambda t: t.created_at)
            if (state is None or t.state == state)
            and (rep_id is None or t.rep_id == rep_id)
            and (lead_id is None or t.lead_id == lead_id)
        ]
        return {"tasks": tasks, "count": len(tasks)}

    @app.get("/v1/calls/tasks/{task_id}", dependencies=auth)
    def get_task(task_id: str) -> dict:
        task = store.load_engine().tasks.get(task_id)
        if task is None:
            raise HTTPException(404, f"unknown task {task_id}")
        return task_json(task)

    def _change(task_id: str, action) -> tuple[CallTask, Any]:
        try:
            with store.engine() as engine:
                result = action(engine)
                return engine.tasks[task_id], result
        except KeyError:
            raise HTTPException(404, f"unknown task {task_id}") from None
        except TransitionError as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/v1/calls/tasks/{task_id}/outcome", dependencies=auth)
    def outcome(task_id: str, body: OutcomeIn) -> dict:
        _aware(body.at, "at")
        holds: list[dict[str, Any]] = []
        try:
            with store.engine_and_holds() as (engine, book):
                hint = engine.complete(task_id, body.outcome, body.at)
                task = engine.tasks[task_id]
                if hold_planner is not None:
                    holds = end_task_holds(hold_planner, book, task_id, body.outcome, body.at)
        except KeyError:
            raise HTTPException(404, f"unknown task {task_id}") from None
        except TransitionError as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return {"task": task_json(task), "sequence_hint": hint, "holds": holds}

    @app.post("/v1/calls/tasks/{task_id}/callback", dependencies=auth)
    def callback(task_id: str, body: CallbackIn) -> dict:
        _aware(body.at, "at")
        _aware(body.callback_at, "callback_at")
        task, _ = _change(
            task_id, lambda e: e.schedule_callback(task_id, body.at, body.callback_at)
        )
        return {"task": task_json(task)}

    @app.post("/v1/calls/tasks/{task_id}/reassign", dependencies=auth)
    def reassign(task_id: str, body: ReassignIn) -> dict:
        _aware(body.at, "at")
        task, _ = _change(task_id, lambda e: e.reassign(task_id, body.rep_id, body.at))
        return {"task": task_json(task)}

    @app.post("/v1/calls/queue/plan", dependencies=auth)
    def queue_plan(req: PlanRequest) -> dict:
        _aware(req.as_of, "as_of")
        total = sum(len(v) for v in req.queues.values())
        if total > MAX_QUEUE_ENTRIES:
            raise HTTPException(422, f"{total} queue entries; at most {MAX_QUEUE_ENTRIES}")
        queues = {
            rep: [QueueEntry(e.id, e.number, e.called, e.created_at) for e in entries]
            for rep, entries in req.queues.items()
        }
        for entries in queues.values():
            for e in entries:
                _aware(e.created_at, "created_at")
        with store.engine() as engine:
            released = [t.task_id for t in engine.release_due(req.as_of)]
            tasks = list(engine.tasks.values())
        plan = plan_queue_sync(tasks, queues, store.load_phone_map(), req.as_of, calling_hours)
        return {"released": released, "plan": plan_json(plan)}

    @app.post("/v1/calls/queue/commit", dependencies=auth)
    def queue_commit(req: CommitRequest) -> dict:
        tasks = store.load_engine().tasks
        written, rejected = [], []
        with store.phone_map() as phone_map:
            for i, row in enumerate(req.rows):
                task = tasks.get(row.task_id)
                if row.queued_at.tzinfo is None or row.queued_at.utcoffset() is None:
                    reason = "queued_at must carry a timezone offset"
                elif task is None:
                    reason = "unknown task"
                elif task.lead_id != row.lead_id or task.phone != row.phone:
                    reason = "row does not match the task's lead and phone"
                else:
                    reason = None
                if reason:
                    rejected.append({"index": i, "phone": row.phone, "reason": reason})
                    continue
                phone_map.rows[row.phone] = MapRow(
                    row.lead_id, row.task_id, row.rep_id, row.queued_at
                )
                written.append(row.phone)
        return {"written": written, "rejected": rejected}

    @app.post("/v1/calls/queue/sync", dependencies=auth)
    def queue_sync(req: Annotated[SyncRequest | None, Body()] = None) -> dict:
        """The scheduled tick for n8n (n8n 2.x ships without Execute Command). 200 with the
        report whenever the tick ran — `ok: false` means look, not retry: the next tick
        replans from the live queues. Plain `def`: FastAPI runs it in a worker thread."""
        if sync is None:
            raise HTTPException(503, "queue sync is not configured (CALLS_AIRCALL_USER_MAP)")
        as_of = (req.as_of if req else None) or datetime.now(UTC)
        _aware(as_of, "as_of")
        try:
            return run_tick(store, sync, as_of, transport=sync_transport)
        except TickBusy as exc:
            raise HTTPException(409, str(exc)) from None

    @app.post("/v1/calls/aircall/webhooks/check", dependencies=auth)
    def aircall_webhook_check(req: Annotated[WebhookCheckIn | None, Body()] = None) -> dict:
        """Is Aircall still delivering to the intake? 200 with the check whenever Aircall
        was asked (`alert: true` = tell a human); 503 when not configured. Tokens from the
        list read are dropped while parsing and never appear in the answer."""
        if webhook_expected is None or sync is None:
            raise HTTPException(
                503, "webhook check is not configured (CALLS_AIRCALL_WEBHOOK_URL / _EVENTS)"
            )
        client = AircallQueueClient(
            sync_transport or UrllibTransport(timeout=sync.timeout),
            sync.authorization,
            base_url=sync.base_url,
        )
        apply = bool(req and req.apply)
        return check_webhooks(client, webhook_expected, apply=apply).as_json()

    @app.post("/v1/calls/voice/dispatch", dependencies=auth)
    def voice_dispatch(req: Annotated[VoiceDispatchRequest | None, Body()] = None) -> dict:
        """The scheduled AI-voice tick. 200 with the report whenever the tick ran; `ok:
        false` means a person should look (outcome_unknown, needs_review, rejected, a
        stopped tick) — re-running it never redials blind. Plain `def`: worker thread."""
        if voice is None or not voice_rep:
            raise HTTPException(503, "voice dispatch is not configured (CALLS_VOICE_AGENT_ID)")
        req = req or VoiceDispatchRequest()
        as_of = req.as_of or datetime.now(UTC)
        _aware(as_of, "as_of")
        report = dispatch_due(
            store, voice, voice_rep, as_of, limit=req.limit, contexts=req.contexts
        )
        replay = _replay_deferred()  # events Aircall sent while this tick held a claim
        report["deferred_replay"] = replay["counts"]
        return report

    @app.put("/v1/calls/consent/{lead_id}", dependencies=auth)
    def put_consent(lead_id: str, body: ConsentIn) -> dict:
        """Record why this lead may be rung by an AI agent on this number. A re-send of the
        same record is a no-op (`changed: false`)."""
        _aware(body.captured_at, "captured_at")
        phone = normalise_phone(body.phone)
        if phone is None:
            raise HTTPException(422, "phone is not a usable E.164 number")
        if body.basis not in BASES:
            raise HTTPException(422, f"basis must be one of {list(BASES)}")
        try:
            record = ConsentRecord(
                lead_id, phone, body.basis, body.evidence, body.captured_at, body.source
            )
            stored, changed = store.put_consent(record)
        except ConsentConflict as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return {"consent": consent_json(stored), "changed": changed}

    @app.post("/v1/calls/consent/{lead_id}/withdraw", dependencies=auth)
    def withdraw_consent(lead_id: str, body: WithdrawIn) -> dict:
        at = body.at or datetime.now(UTC)
        _aware(at, "at")
        result = store.withdraw_consent(lead_id, at, body.evidence)
        if result is None:
            raise HTTPException(404, "no consent record for this lead")
        return {"consent": consent_json(result[0]), "changed": result[1]}

    @app.get("/v1/calls/consent/{lead_id}", dependencies=auth)
    def get_consent(lead_id: str) -> dict:
        record = store.consent_for(lead_id)
        if record is None:
            raise HTTPException(404, "no consent record for this lead")
        return {"consent": consent_json(record)}

    @app.get("/v1/calls/voice/attempts", dependencies=auth)
    def voice_attempts(
        state: str | None = None, limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 100
    ) -> dict:
        """The attempt ledger for a person: `count` is the total, `attempts` the first
        `limit` by key; `claimed` = a dispatch is sending right now (do not resolve yet)."""
        if state is not None and state not in ATTEMPT_STATES:
            raise HTTPException(422, f"state must be one of {ATTEMPT_STATES}")
        now = datetime.now(UTC)
        rows = store.voice_attempt_claims(state)
        return {
            "count": len(rows),
            "attempts": [
                {"task_id": a.task_id, "lead_id": a.lead_id, **attempt_json(a),
                 "claimed": until is not None and until > now}
                for a, until in rows[:limit]
            ],
        }  # fmt: skip

    @app.post("/v1/calls/voice/attempts/{key}/resolve", dependencies=auth)
    def voice_resolve(key: str, req: ResolveRequest) -> dict:
        """A person checked the provider for an `outcome_unknown` attempt. `not_placed`: the
        next tick may re-send (through every gate) without a lookup; `adopt`: the call
        exists, take its id. Timed by the server's clock, so a claim cannot be dodged."""
        if req.resolution not in RESOLUTIONS:
            raise HTTPException(422, f"resolution must be one of {RESOLUTIONS}")
        try:
            a = store.resolve_voice_attempt(
                key, req.resolution, datetime.now(UTC), req.note, req.call_id, req.provider_status
            )
        except KeyError:
            raise HTTPException(404, "unknown voice attempt") from None
        except ResolveConflict as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        return {"task_id": a.task_id, "lead_id": a.lead_id, **attempt_json(a)}

    @app.post("/v1/calls/aircall/webhook")
    def aircall_webhook(payload: Annotated[dict[str, Any], Body()]) -> dict:
        """Aircall cannot send a bearer header: it puts the webhook token in the body.
        Anything authenticated gets a 200 with what happened in `action`: Aircall counts
        every non-2xx or > 5 s answer and disables the webhook after 50 (R6 2026-12-22).
        An AI-voice event for an attempt whose send is claimed right now is parked
        (`deferred`) and applied by the next replay; a half-configured intake answers
        `ignored`. Only a missing token (nothing to check against) is a 503."""
        if not aircall_token:
            raise HTTPException(503, "Aircall intake is not configured")
        if not verify_token(payload.get("token"), aircall_token):
            raise HTTPException(401, "missing or wrong webhook token")
        if str(payload.get("event", "")).startswith("ai_voice_agent."):
            return _voice_webhook(payload)
        if tag_map is None:
            return {
                "action": "ignored",
                "event": payload.get("event"),
                "reason": "disposition intake is not configured (CALLS_AIRCALL_TAG_MAP)",
            }
        try:
            call = parse_aircall(payload)
        except PayloadError as exc:
            return {"action": "rejected", "reason": str(exc)}
        if call is None:
            return {"action": "ignored", "event": payload.get("event")}
        if hold_planner is None:
            first, result = store.once(
                call.key,
                lambda engine, phone_map: apply_disposition(
                    call, tag_map, engine, phone_map, rep_users
                ),
            )
            return result if first else {**result, "duplicate": True}
        planner = hold_planner

        def apply(engine: Any, phone_map: Any, book: HoldBook) -> dict[str, Any]:
            result = apply_disposition(call, tag_map, engine, phone_map, rep_users)
            if result["action"] == "applied":  # a callback keeps the task (and hold) open
                result["holds"] = end_task_holds(
                    planner, book, result["task_id"], result["outcome"], call.at
                )
            return result

        first, result = store.once_with_holds(call.key, apply)
        return result if first else {**result, "duplicate": True}

    def _voice_webhook(payload: dict[str, Any]) -> dict:
        if voice is None or not voice_rep:
            return {"action": "ignored", "reason": "AI voice is not configured"}
        try:
            event = parse_ai_voice(payload)
        except PayloadError as exc:
            return {"action": "rejected", "reason": str(exc)}
        if event is None:
            return {"action": "ignored", "event": payload.get("event")}
        if event.agent_id != voice.agent_id:
            return {"action": "ignored", "reason": "another AI voice agent"}
        first, result = store.apply_voice_webhook(
            event,
            voice.provider.name,
            voice_rep,
            end_reasons,
            datetime.now(UTC),
            summary_map,
            hold_planner=hold_planner,
        )
        if not first:
            return {**result, "duplicate": True}
        matched = result.get("idempotency_key") and result["action"] != "deferred"
        if event.event in ("started", "ended") and matched:
            # this call now has an attempt: apply its summary / escalated parked before
            replayed = _replay_deferred(event.call_id)
            if replayed["results"]:
                result = {**result, "replayed": replayed}
        return result

    def _replay_deferred(call_id: str | None = None) -> dict:
        assert voice is not None and voice_rep
        return store.replay_deferred_voice(
            voice.provider.name,
            voice_rep,
            end_reasons,
            datetime.now(UTC),
            summary_map,
            hold_planner=hold_planner,
            call_id=call_id,
        )

    @app.post("/v1/calls/aircall/deferred/replay", dependencies=auth)
    def replay_deferred() -> dict:
        """Apply AI-voice events parked during a claimed send or while waiting for their
        call id (the voice dispatch route also does this after each tick).
        `counts.deferred` = still claimed / still waiting, kept."""
        if voice is None or not voice_rep:
            raise HTTPException(503, "voice dispatch is not configured (CALLS_VOICE_AGENT_ID)")
        return _replay_deferred()

    def _holds_on() -> HoldPlanner:
        if hold_planner is None:
            raise HTTPException(503, "e-mail holds are not configured (CALLS_HOLD_CAMPAIGNS)")
        return hold_planner

    @app.get("/v1/calls/holds", dependencies=auth)
    def list_holds(state: str | None = None, task_id: str | None = None) -> dict:
        _holds_on()
        rows = [
            {"task_id": h.task_id, "vendor": h.ref.vendor, "campaign_id": h.ref.campaign_id,
             "lead_id": h.ref.lead_id, "state": h.state, "paused_at": h.paused_at.isoformat(),
             "expires_at": h.expires_at.isoformat(),
             "ended_at": h.ended_at.isoformat() if h.ended_at else None,
             "end_reason": h.end_reason}
            for h in sorted(
                store.load_holds().holds.values(),
                key=lambda h: (h.paused_at, h.ref.vendor, h.ref.campaign_id, h.ref.lead_id),
            )
            if (state is None or h.state == state) and (task_id is None or h.task_id == task_id)
        ]  # fmt: skip
        return {"holds": rows, "count": len(rows)}

    @app.get("/v1/calls/holds/outbox", dependencies=auth)
    def hold_outbox(
        state: str | None = None, limit: Annotated[int, Query(ge=1, le=500)] = 100
    ) -> dict:
        _holds_on()
        if state is not None and state not in ("pending", "sent", "failed"):
            raise HTTPException(422, "state must be pending, sent or failed")
        items = store.hold_outbox(state)
        return {"count": len(items), "items": [outbox_json(i) for i in items[:limit]]}

    @app.post("/v1/calls/holds/expire", dependencies=auth)
    def hold_expire(req: Annotated[HoldExpireRequest | None, Body()] = None) -> dict:
        planner = _holds_on()
        as_of = (req.as_of if req else None) or datetime.now(UTC)
        _aware(as_of, "as_of")
        items = store.expire_holds(planner, as_of)
        return {"expired": len(items), "queued": [outbox_json(i) for i in items]}

    readers = {"smartlead": smartlead_paused, "lemlist": lemlist_paused}

    def _reconcile_campaigns(vendor: str, ended_within_days: int) -> dict:
        _holds_on()
        reader = readers[vendor]
        todo = campaigns_to_read(
            store.load_holds().holds.values(),
            datetime.now(UTC),
            timedelta(days=ended_within_days),
            vendor=vendor,
        )
        rows = [
            {"campaign_id": c.campaign_id,
             "holds": {"held": c.held, "released": c.released, "stopped": c.stopped},
             "request": reader.paused_page_request(c.campaign_id)}
            for c in todo
        ]  # fmt: skip
        return {"vendor": vendor, "page_limit": reader.PAGE_LIMIT, "count": len(rows),
                "campaigns": rows}  # fmt: skip

    def _reconcile(vendor: str, req: PausedReconcileIn) -> dict:
        planner = _holds_on()
        as_of = req.as_of or datetime.now(UTC)
        _aware(as_of, "as_of")
        try:
            read = readers[vendor].read_paused_pages(
                req.campaign_id, [(p.offset, p.body) for p in req.pages]
            )
        except IncompletePausedRead as exc:
            raise HTTPException(422, f"incomplete paused read: {exc}") from None
        result, in_flight, queued = store.reconcile_holds(
            planner, vendor, read.campaign_id, read.paused, as_of, apply=req.apply
        )
        return {
            "campaign_id": read.campaign_id,
            "applied": req.apply,
            "read": {"pages": read.pages, "rows": read.rows, "paused": len(read.paused),
                     "not_paused": read.not_paused, "total_leads": read.total},
            "resume": [{"lead_id": a.ref.lead_id, "reason": a.reason} for a in result.resume],
            "in_flight": [r.lead_id for r in in_flight],
            "foreign": [r.lead_id for r in result.foreign],
            "missing": [{"task_id": h.task_id, "lead_id": h.ref.lead_id,
                         "paused_at": h.paused_at.isoformat()} for h in result.missing],
            "queued": [outbox_json(i) for i in queued],
        }  # fmt: skip

    @app.get("/v1/calls/holds/reconcile/smartlead/campaigns", dependencies=auth)
    def hold_reconcile_smartlead_campaigns(
        ended_within_days: Annotated[int, Query(ge=1, le=365)] = 30,
    ) -> dict:
        """The campaigns a reconcile pass reads, each with its first page request
        (`offset` 0; the caller steps it by `page_limit` until a short page)."""
        return _reconcile_campaigns("smartlead", ended_within_days)

    @app.post("/v1/calls/holds/reconcile/smartlead", dependencies=auth)
    def hold_reconcile_smartlead(req: PausedReconcileIn) -> dict:
        """Compare one campaign's paused leads with this lab's holds. An incomplete read
        (gap, moving total, row without lead id / status) is refused with 422 and changes
        nothing: reconcile against part of the set would resume or flag the wrong leads."""
        return _reconcile("smartlead", req)

    @app.get("/v1/calls/holds/reconcile/lemlist/campaigns", dependencies=auth)
    def hold_reconcile_lemlist_campaigns(
        ended_within_days: Annotated[int, Query(ge=1, le=365)] = 30,
    ) -> dict:
        """The lemlist campaigns with holds, each with its first page request."""
        return _reconcile_campaigns("lemlist", ended_within_days)

    @app.post("/v1/calls/holds/reconcile/lemlist", dependencies=auth)
    def hold_reconcile_lemlist(req: PausedReconcileIn) -> dict:
        """As the Smartlead route, from lemlist pages (bare lists of leads with `_id` and
        `isPaused`). A gap, a non-list body, a row without `_id` / boolean `isPaused`
        or a lead on two pages is refused with 422 and changes nothing."""
        return _reconcile("lemlist", req)

    @app.post("/v1/calls/holds/outbox/claim", dependencies=auth)
    def hold_claim(req: Annotated[HoldClaimRequest | None, Body()] = None) -> dict:
        """The relay's read: send each `request` through the sequencer's API, then post the
        answer to `.../{id}/result`. Claims use the server's clock, so a caller cannot
        step around another relay's claim."""
        _holds_on()
        req = req or HoldClaimRequest()
        items = store.claim_hold_actions(datetime.now(UTC), req.limit)
        return {"count": len(items), "items": [outbox_json(i) for i in items]}

    @app.post("/v1/calls/holds/outbox/{item_id}/result", dependencies=auth)
    def hold_result(item_id: int, body: HoldResultIn) -> dict:
        _holds_on()
        given = {"result", "status_code"} & body.model_fields_set
        if len(given) != 1:
            raise HTTPException(422, "give exactly one of result or status_code")
        result = body.result if "result" in given else relay_result(body.status_code)
        if result not in HOLD_RESULTS:
            raise HTTPException(422, f"result must be one of {HOLD_RESULTS}")
        try:
            item = store.finish_hold_action(item_id, result, datetime.now(UTC), body.error)
        except KeyError:
            raise HTTPException(404, f"unknown outbox item {item_id}") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return outbox_json(item)

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True, "version": __version__}

    return app


def _no_action(ref: SequenceRef) -> HoldAction:
    return HoldAction("none", ref, "task_cancelled_by_stop_fact")


def hold_planner_from_env(env: Mapping[str, str]) -> HoldPlanner | None:
    """`CALLS_HOLD_CAMPAIGNS`: comma-separated campaign ids, or `*` for every campaign;
    unset = holds off. `CALLS_HOLD_LEASE_HOURS` (48), `CALLS_HOLD_RESUME_DELAY_DAYS` (0)."""
    raw = env.get("CALLS_HOLD_CAMPAIGNS", "").strip()
    if not raw:
        return None
    campaigns = None if raw == "*" else [c.strip() for c in raw.split(",") if c.strip()]
    if campaigns == []:
        raise RuntimeError("CALLS_HOLD_CAMPAIGNS lists no campaign")
    try:
        lease = timedelta(hours=float(env.get("CALLS_HOLD_LEASE_HOURS", "48")))
        delay = int(env.get("CALLS_HOLD_RESUME_DELAY_DAYS", "0"))
        return HoldPlanner(lease, delay, campaigns)
    except ValueError as exc:
        raise RuntimeError(f"e-mail holds misconfigured: {exc}") from None


def consent_policy_from_env(env: Mapping[str, str]) -> ConsentPolicy:
    """`CALLS_VOICE_CONSENT_BASES` (comma list, default `express_written`) and optional
    `CALLS_VOICE_CONSENT_MAX_AGE_DAYS`. There is no switch to turn the gate off."""
    raw = env.get("CALLS_VOICE_CONSENT_BASES", "").strip() or "express_written"
    bases = frozenset(b.strip() for b in raw.split(",") if b.strip())
    raw_age = env.get("CALLS_VOICE_CONSENT_MAX_AGE_DAYS", "").strip()
    try:
        max_age = timedelta(days=float(raw_age)) if raw_age else None
        return ConsentPolicy(bases, max_age)
    except (ValueError, OverflowError) as exc:
        raise RuntimeError(f"AI-voice consent policy misconfigured: {exc}") from None


def app_from_env() -> FastAPI:
    """App for `uvicorn --factory calls.api:app_from_env`; refuses to start without a token,
    because the API holds lead phone numbers and can cancel or reassign tasks."""
    token = os.environ.get("CALLS_API_TOKEN", "").strip()
    if not token:
        raise RuntimeError("CALLS_API_TOKEN is not set; refusing to serve without auth")
    path = os.environ.get("CALLS_DB_PATH", "calls.db")
    aircall_token = os.environ.get("CALLS_AIRCALL_WEBHOOK_TOKEN", "").strip() or None
    tag_map = None
    if aircall_token:
        raw = os.environ.get("CALLS_AIRCALL_TAG_MAP", "").strip()
        if not raw:
            raise RuntimeError("CALLS_AIRCALL_TAG_MAP (JSON tag -> outcome) is required")
        hours = float(os.environ.get("CALLS_CALLBACK_AFTER_HOURS", "24"))
        tag_map = TagMap(json.loads(raw), timedelta(hours=hours))
    sync = None
    if os.environ.get("CALLS_AIRCALL_USER_MAP", "").strip():
        try:
            sync = config_from_env(os.environ)
        except ConfigError as exc:
            raise RuntimeError(f"queue sync misconfigured: {exc}") from None
    voice, voice_rep = None, None
    agent_id = os.environ.get("CALLS_VOICE_AGENT_ID", "").strip()
    if agent_id:
        voice_rep = os.environ.get("CALLS_VOICE_REP", "").strip()
        if not voice_rep:
            raise RuntimeError("CALLS_VOICE_REP (pseudo-rep owning AI-voice tasks) is required")
        if sync is None:
            raise RuntimeError("AI voice uses the queue sync's Aircall credentials; set them too")
        client = AircallQueueClient(
            UrllibTransport(timeout=sync.timeout), sync.authorization, base_url=sync.base_url
        )
        voice = VoiceDispatcher(
            AircallVoiceProvider(client),
            agent_id,
            hours=sync.hours,
            consent_policy=consent_policy_from_env(os.environ),  # always on: fail closed
        )
    end_reasons = None
    raw_end = os.environ.get("CALLS_VOICE_END_REASON_MAP", "").strip()
    if raw_end:
        if voice is None:
            raise RuntimeError("CALLS_VOICE_END_REASON_MAP is set but AI voice is not")
        hours = float(os.environ.get("CALLS_CALLBACK_AFTER_HOURS", "24"))
        end_reasons = EndReasonMap(json.loads(raw_end), timedelta(hours=hours))
    summary_map = None
    raw_summary = os.environ.get("CALLS_VOICE_SUMMARY_MAP", "").strip()
    if raw_summary:
        if voice is None:
            raise RuntimeError("CALLS_VOICE_SUMMARY_MAP is set but AI voice is not")
        summary_map = SummaryMap(json.loads(raw_summary))
    webhook_expected = None
    hook_url = os.environ.get("CALLS_AIRCALL_WEBHOOK_URL", "").strip()
    hook_events = os.environ.get("CALLS_AIRCALL_WEBHOOK_EVENTS", "").strip()
    if hook_url or hook_events:
        if sync is None:
            raise RuntimeError("the webhook check uses the queue sync's Aircall credentials")
        try:
            webhook_expected = ExpectedWebhook.parse(hook_url, hook_events)
        except ValueError as exc:
            raise RuntimeError(f"webhook check misconfigured: {exc}") from None
    return create_app(
        CallStore(path),
        api_token=token,
        aircall_token=aircall_token,
        tag_map=tag_map,
        sync=sync,
        voice=voice,
        voice_rep=voice_rep,
        end_reasons=end_reasons,
        summary_map=summary_map,
        hold_planner=hold_planner_from_env(os.environ),
        webhook_expected=webhook_expected,
    )
