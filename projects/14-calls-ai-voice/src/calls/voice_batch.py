"""One scheduled AI-voice tick: open CALL tasks of the voice rep -> `CallStore.dispatch_voice`.

Which tasks an AI agent rings is an explicit choice, not a fallback: a task goes to the
voice agent only when its owner is the configured **voice rep**, a pseudo-rep id (e.g.
`ai-voice`) that has no Aircall user id. The queue sync never adds a task of a rep without
a user id to any dialer (`calls.aircall.sync_queues`), so a lead is either in a human
rep's Power Dialer queue or rung by the agent, never both. Moving a task to or from the
agent is the existing `/v1/calls/tasks/{id}/reassign`.

Per tick:

1. due callbacks are released back to CALL (as the queue sync does) — a callback raises
   the attempt number, so it gets a new idempotency key;
2. tasks whose current attempt already has an answer from the provider (queued,
   in progress, final) are `waiting`: counted, not sent again and not charged against
   `limit`, so calls waiting for their outcome cannot starve new tasks;
3. the rest, oldest first, up to `limit`, go through `dispatch_voice` one by one. Before
   each one the task and the lead's stop state are **re-read from the store**, so an
   unsubscribe or a meeting that lands mid-tick stops the next create; with a consent
   policy on the dispatcher, the lead's consent record is read from the store for each
   task too, so a withdrawal that lands mid-tick holds the next create;
4. an exception from a provider (a bug, not an answer) stops the tick: the attempt's claim
   was committed before the send, so the ledger already says `outcome_unknown`, and the
   remaining tasks wait for the next tick instead of repeating the failure.

The report lists one decision per dispatched task, counts by action, the ledger's
`outcome_unknown` attempts (what a person must check: a timeout without a native key, a
crash mid-request) and `ok`, which is false whenever someone should look.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from calls.store import CallStore
from calls.voice import VoiceAttempt, VoiceDispatcher, attempt_key

DEFAULT_LIMIT = 50
MAX_LIMIT = 500
ATTENTION_LIST = 100  # outcome_unknown attempts listed in a report (all are counted)
NEEDS_LOOK = ("needs_review", "outcome_unknown", "rejected", "error")


def attempt_json(attempt: VoiceAttempt | None) -> dict[str, Any] | None:
    if attempt is None:
        return None
    return {
        "idempotency_key": attempt.idempotency_key,
        "state": attempt.state,
        "provider": attempt.provider,
        "provider_call_id": attempt.provider_call_id,
        "provider_status": attempt.provider_status,
        "sends": attempt.sends,
        "expires_at": attempt.expires_at.isoformat(),
        "detail": attempt.detail,
        "confirmed_absent": attempt.confirmed_absent,
        "call_id": attempt.call_id,
        "end_reason": attempt.end_reason,
        "escalation_reason": attempt.escalation_reason,
    }


def dispatch_due(
    store: CallStore,
    dispatcher: VoiceDispatcher,
    voice_rep: str,
    as_of: datetime,
    *,
    limit: int = DEFAULT_LIMIT,
    contexts: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, Any]:
    """Dispatch the voice rep's open CALL tasks; returns the tick report.

    `contexts` maps lead id -> agent variables (first name, company...) sent with that
    lead's call. `dispatcher.stop_reason` is replaced for the tick by the store's live
    stop state and `dispatcher.consent` by the store's consent records; both are put back
    afterwards."""
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    if not voice_rep:
        raise ValueError("voice_rep required")
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be in 1..{MAX_LIMIT}")
    contexts = contexts or {}
    with store.engine() as engine:
        released = [t.task_id for t in engine.release_due(as_of)]
        candidates = sorted(
            (t for t in engine.tasks.values() if t.rep_id == voice_rep and t.state == "call"),
            key=lambda t: (t.created_at, t.task_id),
        )
    ledger = {a.idempotency_key: a for a in store.voice_attempts()}
    waiting: list[str] = []
    due: list[str] = []
    for task in candidates:
        known = ledger.get(attempt_key(task))
        if known is not None and known.state != "outcome_unknown":
            waiting.append(task.task_id)
        else:
            due.append(task.task_id)

    decisions: list[dict[str, Any]] = []
    stopped: str | None = None
    original_stop, original_consent = dispatcher.stop_reason, dispatcher.consent
    dispatcher.consent = store.consent_for
    try:
        for task_id in due[:limit]:
            live = store.load_engine()
            task = live.tasks.get(task_id)
            if task is None or task.state != "call" or task.rep_id != voice_rep:
                state = "gone" if task is None else f"{task.state} / {task.rep_id}"
                decisions.append(
                    {"task_id": task_id, "lead_id": None, "action": "skipped",
                     "reason": f"changed during tick: {state}", "attempt": None}
                )  # fmt: skip
                continue
            dispatcher.stop_reason = live.stop_reason
            try:
                context = dict(contexts.get(task.lead_id, {}))
                d = store.dispatch_voice(dispatcher, task, as_of, context)
            except Exception as exc:  # a bug, not an answer: report it and stop the tick
                stopped = f"{type(exc).__name__}: {exc}"[:300]
                decisions.append(
                    {"task_id": task_id, "lead_id": task.lead_id, "action": "error",
                     "reason": stopped, "attempt": None}
                )  # fmt: skip
                break
            decisions.append(
                {"task_id": task_id, "lead_id": task.lead_id, "action": d.action,
                 "reason": d.reason, "attempt": attempt_json(d.attempt)}
            )  # fmt: skip
    finally:
        dispatcher.stop_reason, dispatcher.consent = original_stop, original_consent

    counts: dict[str, int] = {}
    for d in decisions:
        counts[d["action"]] = counts.get(d["action"], 0) + 1
    unknown = store.voice_attempts("outcome_unknown")
    return {
        "as_of": as_of.isoformat(),
        "voice_rep": voice_rep,
        "released": released,
        "decisions": decisions,
        "counts": counts,
        "waiting": len(waiting),
        "remaining": max(0, len(due) - len(decisions)),
        "stopped": stopped,
        "outcome_unknown": {
            "count": len(unknown),
            "attempts": [
                {"task_id": a.task_id, "lead_id": a.lead_id, **attempt_json(a)}
                for a in unknown[:ATTENTION_LIST]
            ],
        },
        "ok": stopped is None and not unknown and not any(counts.get(a) for a in NEEDS_LOOK),
    }


__all__ = ["DEFAULT_LIMIT", "MAX_LIMIT", "attempt_json", "dispatch_due"]
