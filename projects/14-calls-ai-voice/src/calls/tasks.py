"""Call tasks from engagement, beside the sequence: CALL -> Callback -> Done.

Sequences that wait on a manual call step stall when callers cannot keep up, so a call task
here never pauses or gates the sequence. Engagement (a reply worth a call, repeated opens or
clicks in a short window, a visit to a high-intent page) opens a task for the lead's owning
rep; the sequence keeps running. Only facts that would also stop an e-mail sequence
(unsubscribe, do-not-call, hard bounce, a booked meeting, a "not interested" reply) cancel
the task, and the rep's outcome returns a *hint* for the sequence (`stop` / `continue`) that
the sequencer sync (project 06) may act on.

Rules the engine enforces:
- one open task per lead, whatever the campaign; more engagement is appended as evidence;
- every task names the events that opened it (`evidence`: source + event id + kind);
- a lead with no usable phone, no owner or a do-not-call flag gets no task, but is returned
  with the reason, so the gap is fixed upstream instead of silently skipped;
- events are deduped on (source, event_id); a redelivered webhook changes nothing;
- after a finished task, a new one opens only after `cooldown_days`, unless the trigger is
  a reply (a person who writes back is worth a call even if they were called last week);
- callbacks are capped (`max_attempts`) so a task cannot cycle forever.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from calls.phone import normalise_phone

EVENT_KINDS = (
    "reply",
    "open",
    "click",
    "site_visit",
    "unsubscribe",
    "bounce_hard",
    "meeting_booked",
    "do_not_call",
)
# Reply classes from project 07 (reply routing).
CALL_REPLY_CLASSES = ("interested", "question")
STOP_REPLY_CLASSES = ("not_interested", "unsubscribe", "wrong_person")
STOP_KINDS = ("unsubscribe", "bounce_hard", "meeting_booked", "do_not_call")

STATES = ("call", "callback", "done", "cancelled")
OPEN_STATES = ("call", "callback")
TRANSITIONS = {
    "call": {"callback", "done", "cancelled"},
    "callback": {"call", "done", "cancelled"},
    "done": set(),
    "cancelled": set(),
}
# Rep outcomes on a finished task and what they suggest for the sequence.
OUTCOMES = {
    "connected": "continue",
    "meeting": "stop",
    "not_interested": "stop",
    "do_not_call": "stop",
    "wrong_number": "continue",
    "no_answer": "continue",
    "voicemail": "continue",
    "max_attempts": "continue",
}


class TransitionError(ValueError):
    """A state change the task's current state does not allow."""


@dataclass(frozen=True)
class EngagementEvent:
    source: str
    event_id: str
    lead_id: str
    kind: str
    at: datetime
    campaign: str | None = None
    reply_class: str | None = None
    url: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in EVENT_KINDS:
            raise ValueError(f"unknown event kind {self.kind!r}")
        if not self.source or not self.event_id or not self.lead_id:
            raise ValueError("source, event_id and lead_id are required")
        if self.at.tzinfo is None or self.at.utcoffset() is None:
            raise ValueError("event time must be timezone-aware")
        if self.kind == "reply" and not self.reply_class:
            raise ValueError("a reply event needs reply_class (from reply routing)")

    @property
    def key(self) -> tuple[str, str]:
        return (self.source, self.event_id)


@dataclass(frozen=True)
class Lead:
    lead_id: str
    phone: str | None = None
    owner_rep: str | None = None
    do_not_call: bool = False
    timezone: str | None = None  # IANA zone, e.g. "America/Chicago"; see calls.hours


@dataclass(frozen=True)
class TriggerRules:
    """When engagement is worth a call. Counts are over distinct events in a window."""

    min_opens: int = 3
    min_clicks: int = 2
    window_hours: int = 72
    high_intent_paths: tuple[str, ...] = ("/pricing", "/demo", "/contact")
    cooldown_days: int = 14
    max_attempts: int = 3

    def __post_init__(self) -> None:
        if self.min_opens < 1 or self.min_clicks < 1 or self.window_hours < 1:
            raise ValueError("thresholds and window must be >= 1")
        if self.max_attempts < 1 or self.cooldown_days < 0:
            raise ValueError("max_attempts >= 1 and cooldown_days >= 0 required")


@dataclass
class CallTask:
    task_id: str
    lead_id: str
    rep_id: str
    phone: str
    campaign: str | None
    state: str
    created_at: datetime
    reason: str
    evidence: list[tuple[str, str, str]] = field(default_factory=list)
    attempts: int = 0
    callback_at: datetime | None = None
    outcome: str | None = None
    closed_at: datetime | None = None
    history: list[tuple[datetime, str, str, str]] = field(default_factory=list)
    timezone: str | None = None  # the lead's IANA zone when known (calling-hours gate)

    @property
    def is_open(self) -> bool:
        return self.state in OPEN_STATES

    def _move(self, to: str, at: datetime, note: str) -> None:
        if to not in TRANSITIONS[self.state]:
            raise TransitionError(f"task {self.task_id}: {self.state} -> {to} not allowed")
        self.history.append((at, self.state, to, note))
        self.state = to
        if to in ("done", "cancelled"):
            self.closed_at = at


@dataclass(frozen=True)
class Decision:
    """What one event did. `action` is one of: created, appended, cancelled, skipped,
    not_triggered, duplicate_event, cooldown, stopped_lead."""

    action: str
    lead_id: str
    reason: str
    task: CallTask | None = None


def _aware(at: datetime) -> datetime:
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("time must be timezone-aware")
    return at


class TaskEngine:
    """In-memory task store and rules; persistence is the caller's job (see README)."""

    def __init__(self, rules: TriggerRules | None = None) -> None:
        self.rules = rules or TriggerRules()
        self.tasks: dict[str, CallTask] = {}
        self._seen: set[tuple[str, str]] = set()
        self._events: dict[str, list[EngagementEvent]] = {}
        self._stopped: dict[str, str] = {}

    # -- reading -----------------------------------------------------------------
    def open_task(self, lead_id: str) -> CallTask | None:
        for task in self.tasks.values():
            if task.lead_id == lead_id and task.is_open:
                return task
        return None

    def stop_reason(self, lead_id: str) -> str | None:
        """Why the lead may not be called any more (unsubscribe, DNC, meeting...), or None."""
        return self._stopped.get(lead_id)

    def last_closed(self, lead_id: str) -> CallTask | None:
        closed = [t for t in self.tasks.values() if t.lead_id == lead_id and t.closed_at]
        return max(closed, key=lambda t: t.closed_at) if closed else None

    # -- engagement --------------------------------------------------------------
    def _trigger(self, event: EngagementEvent) -> str | None:
        r = self.rules
        if event.kind == "reply":
            if event.reply_class in CALL_REPLY_CLASSES:
                return f"reply classified {event.reply_class}"
            return None
        if event.kind == "site_visit":
            path = (event.url or "").split("?", 1)[0].split("#", 1)[0].lower()
            for hint in r.high_intent_paths:
                if path.endswith(hint) or f"{hint}/" in path:
                    return f"visited {hint}"
            return None
        if event.kind in ("open", "click"):
            need = r.min_opens if event.kind == "open" else r.min_clicks
            since = event.at - timedelta(hours=r.window_hours)
            count = sum(
                1
                for e in self._events.get(event.lead_id, [])
                if e.kind == event.kind and since <= e.at <= event.at
            )
            if count >= need:
                return f"{count} {event.kind}s within {r.window_hours} h"
        return None

    def _evidence_for(self, event: EngagementEvent) -> list[tuple[str, str, str]]:
        if event.kind not in ("open", "click"):
            return [(event.source, event.event_id, event.kind)]
        since = event.at - timedelta(hours=self.rules.window_hours)
        return [
            (e.source, e.event_id, e.kind)
            for e in self._events.get(event.lead_id, [])
            if e.kind == event.kind and since <= e.at <= event.at
        ]

    def ingest(self, event: EngagementEvent, lead: Lead) -> Decision:
        if lead.lead_id != event.lead_id:
            raise ValueError("event and lead disagree on lead_id")
        if event.key in self._seen:
            return Decision("duplicate_event", lead.lead_id, f"{event.source}:{event.event_id}")
        self._seen.add(event.key)
        self._events.setdefault(lead.lead_id, []).append(event)

        stop = None
        if event.kind in STOP_KINDS:
            stop = event.kind
        elif event.kind == "reply" and event.reply_class in STOP_REPLY_CLASSES:
            stop = f"reply {event.reply_class}"
        if stop:
            self._stopped[lead.lead_id] = stop
            task = self.open_task(lead.lead_id)
            if task:
                task._move("cancelled", event.at, stop)
                task.outcome = None
                return Decision("cancelled", lead.lead_id, stop, task)
            return Decision("stopped_lead", lead.lead_id, stop)

        trigger = self._trigger(event)
        if trigger is None:
            return Decision("not_triggered", lead.lead_id, event.kind)
        if lead.lead_id in self._stopped:
            return Decision("skipped", lead.lead_id, f"lead stopped: {self._stopped[lead.lead_id]}")

        task = self.open_task(lead.lead_id)
        if task:
            for item in self._evidence_for(event):
                if item not in task.evidence:
                    task.evidence.append(item)
            if lead.timezone:  # a zone learned later (enrichment, CRM) reaches the gate
                task.timezone = lead.timezone
            return Decision("appended", lead.lead_id, trigger, task)

        last = self.last_closed(lead.lead_id)
        if (
            last
            and event.kind != "reply"
            and event.at < last.closed_at + timedelta(days=self.rules.cooldown_days)
        ):
            return Decision("cooldown", lead.lead_id, f"last task closed {last.closed_at:%F}")

        if lead.do_not_call:
            return Decision("skipped", lead.lead_id, "do_not_call")
        phone = normalise_phone(lead.phone)
        if phone is None:
            return Decision("skipped", lead.lead_id, "no_usable_phone")
        if not lead.owner_rep:
            return Decision("skipped", lead.lead_id, "no_owner_rep")

        seed = f"{lead.lead_id}|{event.source}|{event.event_id}"
        task = CallTask(
            task_id="ct_" + hashlib.sha256(seed.encode()).hexdigest()[:16],
            lead_id=lead.lead_id,
            rep_id=lead.owner_rep,
            phone=phone,
            campaign=event.campaign,
            state="call",
            created_at=event.at,
            reason=trigger,
            evidence=self._evidence_for(event),
            timezone=lead.timezone or None,
        )
        task.history.append((event.at, "", "call", trigger))
        self.tasks[task.task_id] = task
        return Decision("created", lead.lead_id, trigger, task)

    # -- rep actions -------------------------------------------------------------
    def _get(self, task_id: str) -> CallTask:
        try:
            return self.tasks[task_id]
        except KeyError:
            raise KeyError(f"unknown task {task_id}") from None

    def complete(self, task_id: str, outcome: str, at: datetime) -> str:
        """Close a task with the rep's outcome; returns the sequence hint."""
        if outcome not in OUTCOMES:
            raise ValueError(f"unknown outcome {outcome!r}; map vendor dispositions first")
        task = self._get(task_id)
        _aware(at)
        task._move("done", at, outcome)
        task.attempts += 1
        task.outcome = outcome
        if outcome in ("do_not_call", "meeting", "not_interested"):
            self._stopped[task.lead_id] = f"call outcome {outcome}"
        return OUTCOMES[outcome]

    def stop_lead(self, lead_id: str, reason: str) -> bool:
        """Record a stop fact heard after the lead's task closed (an AI-voice summary that
        says do-not-call after the end reason already closed the task). No new task is
        ever opened for the lead again. Returns False if it was already stopped."""
        if not reason:
            raise ValueError("reason required")
        if lead_id in self._stopped:
            return False
        self._stopped[lead_id] = reason
        return True

    def schedule_callback(self, task_id: str, at: datetime, callback_at: datetime) -> CallTask:
        """Rep tried and wants another go later. Past the attempt cap the task is closed."""
        task = self._get(task_id)
        _aware(at)
        _aware(callback_at)
        if callback_at <= at:
            raise ValueError("callback_at must be after the time it was set")
        if task.attempts + 1 >= self.rules.max_attempts:
            self.complete(task_id, "max_attempts", at)
            return task
        task._move("callback", at, f"callback at {callback_at.isoformat()}")
        task.attempts += 1
        task.callback_at = callback_at
        return task

    def release_due(self, as_of: datetime) -> list[CallTask]:
        """Callbacks whose time has come go back to CALL (and so back into the queue)."""
        _aware(as_of)
        due = []
        for task in self.tasks.values():
            if task.state == "callback" and task.callback_at and task.callback_at <= as_of:
                task._move("call", as_of, "callback due")
                task.callback_at = None
                due.append(task)
        return due

    def reassign(self, task_id: str, rep_id: str, at: datetime) -> CallTask:
        task = self._get(task_id)
        if not task.is_open:
            raise TransitionError(f"task {task_id} is {task.state}; cannot reassign")
        if not rep_id:
            raise ValueError("rep_id required")
        task.history.append((_aware(at), task.state, task.state, f"reassigned to {rep_id}"))
        task.rep_id = rep_id
        return task
