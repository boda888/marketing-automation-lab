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
``GET  /healthz``

Status codes, chosen for n8n's HTTP Request node:

- 200 when the request was processed — a batch with rejected items is still a 200 and lists
  them in ``rejected`` (one malformed webhook must not block the rest of the batch);
- 404 unknown task; 409 a state change the task does not allow (e.g. an outcome on a
  cancelled task — the lead unsubscribed while the rep was dialling); 422 a request that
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
from datetime import datetime
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

from . import __version__
from .queue import MapRow, QueueEntry, QueuePlan, plan_queue_sync
from .store import CallStore, task_to_doc
from .tasks import CallTask, EngagementEvent, Lead, TransitionError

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


class ItemIn(BaseModel):
    event: EventIn
    lead: LeadIn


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
        "foreign": [
            {"rep_id": rep, "entry_id": entry_id, "number": number}
            for rep, entry_id, number in plan.foreign
        ],
        "is_empty": plan.is_empty,
    }


def _aware(at: datetime, name: str) -> None:
    if at.tzinfo is None or at.utcoffset() is None:
        raise HTTPException(422, f"{name} must carry a timezone offset")


def create_app(store: CallStore, api_token: str | None = None) -> FastAPI:
    app = FastAPI(title="14 calls", version=__version__)

    def require_token(authorization: str | None = Header(default=None)) -> None:
        if api_token is None:
            return
        supplied = (authorization or "").removeprefix("Bearer ").encode()
        if not authorization or not hmac.compare_digest(supplied, api_token.encode()):
            raise HTTPException(401, "missing or wrong bearer token")

    auth = [Depends(require_token)]

    @app.post("/v1/calls/events", dependencies=auth)
    def events(req: EventsRequest) -> dict:
        parsed: list[tuple[int, EngagementEvent, Lead]] = []
        rejected = []
        for i, item in enumerate(req.items):
            try:
                event = EngagementEvent(**item.event.model_dump())
                lead = Lead(**item.lead.model_dump())
                if lead.lead_id != event.lead_id:
                    raise ValueError("event and lead disagree on lead_id")
            except ValueError as exc:
                rejected.append({"index": i, "reason": str(exc)})
                continue
            parsed.append((i, event, lead))
        decisions = []
        with store.engine() as engine:
            for i, event, lead in parsed:
                d = engine.ingest(event, lead)
                decisions.append(
                    {
                        "index": i,
                        "action": d.action,
                        "lead_id": d.lead_id,
                        "reason": d.reason,
                        "task": None if d.task is None else task_json(d.task),
                    }
                )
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
        task, hint = _change(task_id, lambda e: e.complete(task_id, body.outcome, body.at))
        return {"task": task_json(task), "sequence_hint": hint}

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
        plan = plan_queue_sync(tasks, queues, store.load_phone_map(), req.as_of)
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

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True, "version": __version__}

    return app


def app_from_env() -> FastAPI:
    """App for `uvicorn --factory calls.api:app_from_env`; refuses to start without a token,
    because the API holds lead phone numbers and can cancel or reassign tasks."""
    token = os.environ.get("CALLS_API_TOKEN", "").strip()
    if not token:
        raise RuntimeError("CALLS_API_TOKEN is not set; refusing to serve without auth")
    path = os.environ.get("CALLS_DB_PATH", "calls.db")
    return create_app(CallStore(path), api_token=token)
