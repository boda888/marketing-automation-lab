"""Aircall `ai_voice_agent.*` webhooks -> the voice attempt and its task.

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

`ai_voice_agent.summary` carries `extracted_data` — the answers to the agent's intake
questions (a dict in the client model; the field names are whatever the account's agent
asks, so nothing is assumed). A configured `SummaryMap` turns answers into one of the
*stop* outcomes `meeting` / `not_interested` / `do_not_call`:

- `do_not_call` heard anywhere in the answers wins over everything (a lead who asked not to
  be called is never called again, whatever else they said); it closes an open task even
  when the task was reassigned to a person, and stops the lead when the task is closed
  already (by the `ended` end reason, typically with a weaker `connected`);
- `meeting` / `not_interested` close the task only while it is open and on the voice rep;
  two different ones -> `needs_review`; heard after the task closed with a weaker outcome,
  the lead is stopped (`stopped`) but the closed task's outcome is not rewritten;
- no map, no answers or no mapped answer -> `recorded` (the attempt and task are untouched).
Only the answer *keys* are echoed in the stored result: values may be a name or an e-mail.

`ai_voice_agent.escalated` keeps `escalation_reason` on the attempt as evidence and touches
nothing else: the person who took the call tags it, and `call.tagged` decides the outcome.
Neither event carries `external_caller_number` in the model (every event carries `call_id`
and `ai_voice_agent_session_id`, but the attempt knows neither before `started` /
`ended`), so both join by `call_id` only. One that arrives before `started` / `ended` gave
the attempt its call id is parked (`deferred`) while an open attempt of the provider still
waits for its call id, for at most `AWAIT_CALL_ID`; the route replays it as soon as
`started` / `ended` match, and every replay retries it. After the window it is `unmatched`.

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
from calls.tasks import OUTCOMES, TaskEngine, TransitionError
from calls.voice import FINAL_STATES, VoiceAttempt, apply_status

VOICE_EVENTS = (
    "ai_voice_agent.started",
    "ai_voice_agent.ended",
    "ai_voice_agent.escalated",
    "ai_voice_agent.summary",
)
SUMMARY_OUTCOMES = ("meeting", "not_interested", "do_not_call")
MAX_REASON = 200
END_REASONS = ("answered", "escalated", "disconnected", "caller_hung_up")
MATCHABLE_STATES = ("queued", "in_progress", "outcome_unknown")
SKEW = timedelta(minutes=5)
# Events that join by call id only, and how long one waits for `started` / `ended`.
CALL_ID_ONLY_EVENTS = ("escalated", "summary")
AWAIT_CALL_ID = timedelta(hours=1)


class EndReasonMap(TagMap):
    """`call_end_reason` -> task outcome (or `callback`); keys must be known end reasons."""

    def __init__(self, mapping: Mapping[str, str], callback_after: timedelta) -> None:
        unknown = sorted(k for k in mapping if k.strip().casefold() not in END_REASONS)
        if unknown:
            raise ValueError(f"unknown call_end_reason {unknown}; expected one of {END_REASONS}")
        super().__init__(mapping, callback_after)

    def outcome(self, reason: str | None) -> str | None:
        return self.by_name.get(reason.casefold()) if reason else None


def _answer_text(value: Any) -> str | None:
    """An intake answer as a comparable string; lists, objects and blanks -> None."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float | str):
        text = str(value).strip().casefold()
        return text or None
    return None


class SummaryMap:
    """`extracted_data` answers -> a stop outcome. Config: `{field: {answer: outcome}}`,
    e.g. `{"book_meeting": {"yes": "meeting"}, "interested": {"no": "not_interested"},
    "do_not_call": {"true": "do_not_call"}}`. Field names and answers compare trimmed and
    case-insensitively; booleans compare as `true` / `false`."""

    def __init__(self, mapping: Mapping[str, Mapping[str, str]]) -> None:
        self.rules: dict[str, dict[str, str]] = {}
        for field_name, answers in mapping.items():
            key = field_name.strip().casefold()
            if not key or not isinstance(answers, Mapping) or not answers:
                raise ValueError(f"field {field_name!r} needs a non-empty answer map")
            if key in self.rules:
                raise ValueError(f"field {field_name!r} given twice")
            rule: dict[str, str] = {}
            for answer, outcome in answers.items():
                if outcome not in SUMMARY_OUTCOMES:
                    raise ValueError(
                        f"{field_name!r}={answer!r} maps to {outcome!r}; "
                        f"expected one of {SUMMARY_OUTCOMES}"
                    )
                text = _answer_text(answer)
                if text is None:
                    raise ValueError(f"empty answer for field {field_name!r}")
                if rule.get(text, outcome) != outcome:
                    raise ValueError(f"{field_name!r}={answer!r} maps to two outcomes")
                rule[text] = outcome
            self.rules[key] = rule

    def outcomes(self, answers: Mapping[str, Any]) -> set[str]:
        found = set()
        for name, value in answers.items():
            rule = self.rules.get(str(name).strip().casefold())
            text = _answer_text(value)
            if rule is not None and text is not None and text in rule:
                found.add(rule[text])
        return found

    def outcome(self, answers: Mapping[str, Any] | None) -> tuple[str | None, str]:
        """(outcome, "") or (None, why). `do_not_call` beats every other answer."""
        if not answers:
            return None, "no answers"
        found = self.outcomes(answers)
        if "do_not_call" in found:
            return "do_not_call", ""
        if len(found) > 1:
            return None, "conflicting answers: " + ", ".join(sorted(found))
        if not found:
            return None, "no mapped answer"
        return found.pop(), ""


@dataclass(frozen=True)
class VoiceCallEvent:
    event: str  # "started" | "ended" | "escalated" | "summary"
    call_id: str
    agent_id: str
    number: str | None  # E.164, or None when absent / not a usable number
    started_at: datetime
    at: datetime  # ended_at for `ended`, else started_at
    end_reason: str | None = None
    escalation_reason: str | None = None
    answers: Mapping[str, Any] | None = None  # summary: extracted_data

    @property
    def key(self) -> str:
        return f"aircall_ai:{self.call_id}:{self.event}"


def parse_ai_voice(payload: Mapping[str, Any]) -> VoiceCallEvent | None:
    """The call in an `ai_voice_agent.*` event; `None` for other events. Raises
    `PayloadError`."""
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
    escalation = None
    answers = None
    if kind == "escalated":
        raw = data.get("escalation_reason")
        if raw is not None and not isinstance(raw, str):
            raise PayloadError("data.escalation_reason must be a string")
        escalation = (raw or "").strip()[:MAX_REASON] or None
    elif kind == "summary":
        raw = data.get("extracted_data")
        if raw is not None and not isinstance(raw, Mapping):
            raise PayloadError("data.extracted_data must be an object")
        answers = dict(raw) if raw else None
    return VoiceCallEvent(
        event=kind,
        call_id=str(call_id),
        agent_id=agent.strip(),
        number=normalise_phone(data.get("external_caller_number")),
        started_at=started,
        at=at,
        end_reason=reason,
        escalation_reason=escalation,
        answers=answers,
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
    summary_map: SummaryMap | None = None,
) -> dict[str, Any]:
    """Move the matched attempt (in place) and, on `ended` / `summary`, its task. Returns a
    JSON-safe result whose `action` is one of: recorded, stale, applied, callback,
    needs_review, late, escalated, stopped."""
    base: dict[str, Any] = {
        "call_id": event.call_id,
        "event": event.event,
        "task_id": attempt.task_id,
        "lead_id": attempt.lead_id,
        "idempotency_key": attempt.idempotency_key,
    }
    if event.event == "summary":
        return _apply_summary(event, attempt, engine, voice_rep, summary_map, base)
    if event.event == "escalated":
        attempt.escalation_reason = event.escalation_reason
        return {
            **base,
            "action": "escalated",
            "escalation_reason": event.escalation_reason,
            "attempt_state": attempt.state,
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


def _apply_summary(
    event: VoiceCallEvent,
    attempt: VoiceAttempt,
    engine: TaskEngine,
    voice_rep: str,
    summary_map: SummaryMap | None,
    base: dict[str, Any],
) -> dict[str, Any]:
    base = {**base, "answer_keys": sorted(str(k) for k in event.answers or {})}
    if summary_map is None:
        return {**base, "action": "recorded", "reason": "no summary map"}
    outcome, why = summary_map.outcome(event.answers)
    task = engine.tasks.get(attempt.task_id)
    if outcome is None:
        action = "needs_review" if why.startswith("conflicting") else "recorded"
        return {**base, "action": action, "reason": why}
    base["outcome"] = outcome
    if task is None:
        return {**base, "action": "needs_review", "reason": "attempt's task not found"}
    if not task.is_open:
        if task.outcome in SUMMARY_OUTCOMES or engine.stop_reason(task.lead_id):
            return {**base, "action": "late", "task_state": task.state}
        engine.stop_lead(task.lead_id, f"ai voice summary {outcome}")
        return {
            **base,
            "action": "stopped",
            "sequence_hint": OUTCOMES[outcome],
            "task_state": task.state,
            "task_outcome": task.outcome,
        }
    if task.rep_id != voice_rep and outcome != "do_not_call":
        return {**base, "action": "needs_review", "reason": "task no longer on the voice rep"}
    try:
        hint = engine.complete(task.task_id, outcome, event.at)
    except TransitionError as exc:
        return {**base, "action": "needs_review", "reason": str(exc)}
    return {**base, "action": "applied", "sequence_hint": hint, "task_state": task.state}


__all__ = [
    "AWAIT_CALL_ID",
    "CALL_ID_ONLY_EVENTS",
    "SUMMARY_OUTCOMES",
    "SummaryMap",
    "END_REASONS",
    "EndReasonMap",
    "VOICE_EVENTS",
    "VoiceCallEvent",
    "apply_voice_event",
    "match_attempt",
    "parse_ai_voice",
]
