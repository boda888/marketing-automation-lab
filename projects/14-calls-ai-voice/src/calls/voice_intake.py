"""Aircall `ai_voice_agent.started` / `.ended` webhooks -> the voice attempt and its task.

Payload as the `aircall-api` 2.1.0 client models it (`models/ai_voice_agent.py`
`AIVoiceAgent`, read 2026-12-03 and 2026-12-15; developer.aircall.io does not resolve from the
build environment, so nothing here was checked against a live delivery):

    {event: "ai_voice_agent.started" | "ai_voice_agent.ended" | ...escalated | ...summary,
     token, data: {id (= call_id), call_id, call_uuid, ai_voice_agent_id,
                   ai_voice_agent_name, ai_voice_agent_session_id, number_id,
                   external_caller_number, aircall_number,       # started / ended only
                   created_at, started_at, ended_at (UNIX),      # ended_at: ended only
                   call_end_reason: answered | escalated | disconnected | caller_hung_up}}

The outbound request's 202 `id` is a *request* id, and the webhook carries none of the
lab's keys — only the Aircall call id, the agent id and the lead's number. So the join is:

1. an attempt that already holds this `call_id` (a later event for a known call);
2. else the one open attempt (queued / in_progress / outcome_unknown, no call id yet) of
   this provider for this number whose lifetime covers the call's start
   (`created_at - SKEW <= started <= expires_at + SKEW`). None -> `unmatched`; two or
   more -> `needs_review` (never guess which task a call belongs to).

An event from another agent (an inbound agent on the same account) is `ignored`. A call
that exists adopts an `outcome_unknown` attempt — the webhook is the proof the lookup could
not give. `ended` completes the attempt and records `call_end_reason`; the task outcome
comes from a configured map (`EndReasonMap`: reason -> an outcome from `calls.tasks.OUTCOMES`
or `callback`). An unmapped or missing reason leaves the task open with `needs_review`;
the voice tick does not redial it (the attempt is completed), a person posts the outcome.
No default map is shipped: what `answered` means for an outbound agent call (a
conversation? a pick-up by voicemail?) is not documented in anything the lab could open.

Final attempt states never move back, so an out-of-order `started` after `ended` changes
nothing but is still matched by call id (`stale`). A webhook for an attempt whose send is
claimed right now is `claimed`: nothing is written and the route answers 409 so Aircall
redelivers once the dispatch has committed its answer.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from calls.dispositions import CALLBACK, PayloadError, TagMap, _unix
from calls.phone import normalise_phone
from calls.tasks import TaskEngine, TransitionError
from calls.voice import FINAL_STATES, VoiceAttempt, apply_status

VOICE_EVENTS = ("ai_voice_agent.started", "ai_voice_agent.ended")
END_REASONS = ("answered", "escalated", "disconnected", "caller_hung_up")
MATCHABLE_STATES = ("queued", "in_progress", "outcome_unknown")
SKEW = timedelta(minutes=5)


class EndReasonMap(TagMap):
    """`call_end_reason` -> task outcome (or `callback`); keys must be known end reasons."""

    def __init__(self, mapping: Mapping[str, str], callback_after: timedelta) -> None:
        unknown = sorted(k for k in mapping if k.strip().casefold() not in END_REASONS)
        if unknown:
            raise ValueError(f"unknown call_end_reason {unknown}; expected one of {END_REASONS}")
        super().__init__(mapping, callback_after)

    def outcome(self, reason: str | None) -> str | None:
        return self.by_name.get(reason.casefold()) if reason else None


@dataclass(frozen=True)
class VoiceCallEvent:
    event: str  # "started" | "ended"
    call_id: str
    agent_id: str
    number: str | None  # E.164, or None when absent / not a usable number
    started_at: datetime
    at: datetime  # ended_at for `ended`, else started_at
    end_reason: str | None = None

    @property
    def key(self) -> str:
        return f"aircall_ai:{self.call_id}:{self.event}"


def parse_ai_voice(payload: Mapping[str, Any]) -> VoiceCallEvent | None:
    """The call in an `ai_voice_agent.started` / `.ended` event; `None` for other events
    (`escalated` / `summary` are not consumed yet). Raises `PayloadError`."""
    event = payload.get("event")
    if event not in VOICE_EVENTS:
        return None
    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise PayloadError("data must be an object")
    call_id = data.get("call_id", data.get("id"))
    if isinstance(call_id, bool) or not isinstance(call_id, int):
        raise PayloadError("data.call_id must be an integer call id")
    agent = data.get("ai_voice_agent_id")
    if not isinstance(agent, str) or not agent.strip():
        raise PayloadError("data.ai_voice_agent_id is required")
    created = _unix(data.get("created_at"), "data.created_at")
    raw_start = data.get("started_at")
    started = _unix(raw_start, "data.started_at") if raw_start is not None else created
    kind = event.rsplit(".", 1)[1]
    reason = None
    at = started
    if kind == "ended":
        at = _unix(data.get("ended_at"), "data.ended_at")
        raw_reason = data.get("call_end_reason")
        if raw_reason is not None and not isinstance(raw_reason, str):
            raise PayloadError("data.call_end_reason must be a string")
        reason = raw_reason.strip() or None if raw_reason else None
    return VoiceCallEvent(
        event=kind,
        call_id=str(call_id),
        agent_id=agent.strip(),
        number=normalise_phone(data.get("external_caller_number")),
        started_at=started,
        at=at,
        end_reason=reason,
    )


def match_attempt(
    event: VoiceCallEvent, attempts: Iterable[VoiceAttempt], provider: str
) -> tuple[VoiceAttempt | None, str]:
    """(attempt, "") on a match, else (None, "unmatched" | "ambiguous")."""
    pool = [a for a in attempts if a.provider == provider]
    for a in pool:
        if a.call_id == event.call_id:
            return a, ""
    if event.number is None:
        return None, "unmatched"
    found = [
        a
        for a in pool
        if a.call_id is None
        and a.state in MATCHABLE_STATES
        and a.phone == event.number
        and a.created_at - SKEW <= event.started_at <= a.expires_at + SKEW
    ]
    if len(found) == 1:
        return found[0], ""
    return None, "ambiguous" if found else "unmatched"


def apply_voice_event(
    event: VoiceCallEvent,
    attempt: VoiceAttempt,
    engine: TaskEngine,
    voice_rep: str,
    end_map: EndReasonMap | None,
) -> dict[str, Any]:
    """Move the matched attempt (in place) and, on `ended`, its task. Returns a JSON-safe
    result whose `action` is one of: recorded, stale, applied, callback, needs_review, late."""
    base: dict[str, Any] = {
        "call_id": event.call_id,
        "event": event.event,
        "task_id": attempt.task_id,
        "lead_id": attempt.lead_id,
        "idempotency_key": attempt.idempotency_key,
    }
    if attempt.state in FINAL_STATES:
        if attempt.call_id is None:
            attempt.call_id = event.call_id
        return {**base, "action": "stale", "attempt_state": attempt.state}
    was_unknown = attempt.state == "outcome_unknown"
    attempt.call_id = event.call_id
    apply_status(attempt, "IN_PROGRESS" if event.event == "started" else "ENDED", event.at)
    if was_unknown:
        attempt.detail = "adopted: Aircall reported the call by webhook"
    if event.event == "started":
        return {**base, "action": "recorded", "attempt_state": attempt.state}
    attempt.end_reason = event.end_reason
    base.update(attempt_state=attempt.state, end_reason=event.end_reason)
    task = engine.tasks.get(attempt.task_id)
    if task is None:
        return {**base, "action": "needs_review", "reason": "attempt's task not found"}
    if not task.is_open:
        return {**base, "action": "late", "task_state": task.state}
    if task.rep_id != voice_rep:
        return {**base, "action": "needs_review", "reason": "task no longer on the voice rep"}
    outcome = end_map.outcome(event.end_reason) if end_map is not None else None
    if outcome is None:
        why = "no call_end_reason" if not event.end_reason else "unmapped call_end_reason"
        return {**base, "action": "needs_review", "reason": why, "task_state": task.state}
    try:
        if outcome == CALLBACK:
            engine.schedule_callback(task.task_id, event.at, event.at + end_map.callback_after)
            return {**base, "action": "callback", "outcome": outcome, "task_state": task.state}
        hint = engine.complete(task.task_id, outcome, event.at)
    except TransitionError as exc:
        return {**base, "action": "needs_review", "reason": str(exc), "outcome": outcome}
    return {
        **base,
        "action": "applied",
        "outcome": outcome,
        "sequence_hint": hint,
        "task_state": task.state,
    }


__all__ = [
    "END_REASONS",
    "EndReasonMap",
    "VOICE_EVENTS",
    "VoiceCallEvent",
    "apply_voice_event",
    "match_attempt",
    "parse_ai_voice",
]
