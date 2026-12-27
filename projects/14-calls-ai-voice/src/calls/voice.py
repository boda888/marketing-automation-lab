"""AI voice-agent calls behind one interface: gate -> create with the lab's own key -> track.

A human dialer only *queues* a number (calls.queue); an AI voice agent *places* the call,
so everything that would stop a rep must be checked by code before the create request
leaves: the task is still `call`, the lead is not stopped (unsubscribe, meeting, DNC heard
on an earlier call), the number is not on a do-not-call list, the lead has a consent record
for this number that the operator's policy accepts (calls.consent; with a policy set, no
record -> held), and the lead's local time is inside the calling window. A failed gate
creates nothing and says why.

Creation is the dangerous step. A timeout or 5xx after the request left means a call may
or may not exist, and a blind re-send can ring the same person twice. So:

- every attempt has the lab's own idempotency key, derived from the task and its attempt
  number (a callback gets a new key, a retry of the same attempt the same key);
- providers declare whether the key is **native** (a re-send with the same key cannot
  place a second call: Aircall AI Voice Agent answers 409, Retell takes an idempotency key)
  and whether a call can be **looked up by the key** (stored as metadata on the call);
- an answer the lab cannot read (timeout, 5xx, a 200 without a call id — ElevenLabs
  `success: false`) is `outcome_unknown`. The next dispatch re-sends only when that is safe
  (native key), else looks the call up first (found -> adopted, not found -> re-sent), and
  without either the attempt stays `outcome_unknown` for a person to check — never redialled;
- asynchronous creation is a normal state, not an error: Aircall answers 202 with
  `PENDING` and no call yet, then `INITIATED -> IN_PROGRESS -> COMPLETED | FAILED`
  (`aircall-api` 2.1.0 `OutboundCallRequest`, research R6 2026-12-03), and a queued call
  that cannot start before `expires_at` is dropped by the vendor. `expires_at` is the
  earlier of the requested lifetime and the end of the lead's calling window, so a call
  queued behind the vendor's concurrency cap is not placed at 19:00 the lead's time;
- a 4xx rejection (bad number, missing agent variable) is `rejected` and not retried.

Call outcomes (connected, voicemail, DNC heard...) and their effect on the task, sequence
and CRM are the next step (ROADMAP 14, third item); this module tracks the attempt's state.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Literal, Protocol

from calls.consent import ConsentPolicy, ConsentRecord, consent_block
from calls.hours import CallingHours, lead_zone
from calls.tasks import CallTask

CreateStatus = Literal["accepted", "duplicate", "rejected", "unknown"]
# Attempt states: queued (accepted, call not started), in_progress, completed, failed
# (provider says it did not happen / ended in error), rejected (4xx, never retried),
# outcome_unknown (the lab cannot tell whether a call exists).
ATTEMPT_STATES = ("queued", "in_progress", "completed", "failed", "rejected", "outcome_unknown")
FINAL_STATES = ("completed", "failed", "rejected")
# Provider status words -> attempt state. Unknown words are kept as detail, state unchanged.
PROVIDER_STATES = {
    "pending": "queued",
    "queued": "queued",
    "initiated": "in_progress",
    "in_progress": "in_progress",
    "ongoing": "in_progress",
    "completed": "completed",
    "ended": "completed",
    "failed": "failed",
    "error": "failed",
}
MIN_EXPIRY = timedelta(seconds=60)  # Aircall's lower bound for expiration_seconds


class LookupUnsupported(Exception):
    """The provider cannot find a call by the lab's key."""


@dataclass(frozen=True)
class VoiceCallRequest:
    idempotency_key: str
    task_id: str
    lead_id: str
    phone: str  # E.164
    agent_id: str
    expires_at: datetime
    context: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class CreateResult:
    """What the provider answered. `duplicate` = the key was already used (call exists)."""

    status: CreateStatus
    provider_call_id: str | None = None
    provider_status: str | None = None
    http_status: int | None = None
    detail: str = ""


class VoiceProvider(Protocol):
    name: str
    native_idempotency: bool  # a re-send with the same key cannot place a second call

    def create_call(self, request: VoiceCallRequest) -> CreateResult: ...

    def lookup(self, idempotency_key: str) -> CreateResult | None:
        """The call created with this key, `None` when there is none; raises
        `LookupUnsupported` when the provider cannot search by key."""
        ...


@dataclass
class VoiceAttempt:
    idempotency_key: str
    task_id: str
    lead_id: str
    provider: str
    phone: str
    state: str
    created_at: datetime
    updated_at: datetime
    expires_at: datetime
    provider_call_id: str | None = None
    provider_status: str | None = None
    sends: int = 1
    detail: str = ""
    # a person checked the provider and found no call for this key: the next dispatch may
    # re-send without a lookup (cleared again by that send)
    confirmed_absent: bool = False
    # the provider's call id from a webhook (Aircall: the 202 answer is a request id, the
    # call id only arrives with ai_voice_agent.started / .ended) and why the call ended
    call_id: str | None = None
    end_reason: str | None = None
    # `ai_voice_agent.escalated`: why the agent handed the call to a person (evidence only)
    escalation_reason: str | None = None


@dataclass(frozen=True)
class VoiceDecision:
    """`action`: created, held, skipped, in_flight, adopted, needs_review, rejected,
    outcome_unknown."""

    action: str
    task_id: str
    reason: str = ""
    attempt: VoiceAttempt | None = None


def attempt_key(task: CallTask) -> str:
    """Same task and attempt number -> same key; a callback (attempts + 1) -> a new key."""
    seed = f"{task.task_id}|{task.attempts}"
    return "vc_" + hashlib.sha256(seed.encode()).hexdigest()[:24]


def window_end(hours: CallingHours, phone: str, timezone: str | None, as_of: datetime) -> datetime:
    """End of today's calling window in the lead's zone (call `hold_reason` first)."""
    tz = lead_zone(phone, timezone)
    if tz is None:
        raise ValueError("lead zone unknown")
    local = as_of.astimezone(tz)
    return datetime.combine(local.date(), hours.end, tz)


@dataclass
class VoiceDispatcher:
    """Gates, then one create per attempt key. `attempts` is the in-memory ledger
    (key -> attempt); `CallStore.dispatch_voice` persists it with a claim written before
    every send."""

    provider: VoiceProvider
    agent_id: str
    hours: CallingHours | None = None
    lifetime: timedelta = timedelta(hours=1)
    dnc: Collection[str] = frozenset()  # E.164 numbers on a do-not-call list
    stop_reason: Callable[[str], str | None] = lambda lead_id: None
    # with a policy, no call leaves without a consent record that passes it (fail closed);
    # `consent(lead_id)` is replaced per tick by the store's records (calls.voice_batch)
    consent_policy: ConsentPolicy | None = None
    consent: Callable[[str], ConsentRecord | None] = lambda lead_id: None
    attempts: dict[str, VoiceAttempt] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.agent_id:
            raise ValueError("agent_id required")
        if self.lifetime < MIN_EXPIRY:
            raise ValueError("lifetime must be at least 60 s")

    # -- gates -------------------------------------------------------------------
    def _gate(self, task: CallTask, as_of: datetime) -> tuple[str, str] | datetime:
        """(action, reason) when no call may be created, else the call's expiry."""
        if task.state != "call":
            return ("skipped", f"task is {task.state}")
        stop = self.stop_reason(task.lead_id)
        if stop:
            return ("skipped", f"lead stopped: {stop}")
        if task.phone in self.dnc:
            return ("skipped", "do_not_call")
        if self.consent_policy is not None:
            blocked = consent_block(
                self.consent(task.lead_id), self.consent_policy, task.phone, as_of
            )
            if blocked:
                return blocked
        expires = as_of + self.lifetime
        if self.hours is not None:
            held = self.hours.hold_reason(task.phone, task.timezone, as_of)
            if held:
                return ("held", held)
            expires = min(expires, window_end(self.hours, task.phone, task.timezone, as_of))
            if expires - as_of < MIN_EXPIRY:
                return ("held", "calling_window_closing")
        return expires

    # -- dispatch ----------------------------------------------------------------
    def dispatch(
        self,
        task: CallTask,
        as_of: datetime,
        context: Mapping[str, str] | None = None,
        *,
        before_send: Callable[[VoiceAttempt], None] | None = None,
    ) -> VoiceDecision:
        """`before_send(attempt)` runs right before each create request with the attempt as
        it must be recorded if the process dies mid-request (`outcome_unknown`, `sends`
        counted). If it raises, nothing is sent and the in-memory ledger is unchanged."""
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("as_of must be timezone-aware")
        key = attempt_key(task)
        existing = self.attempts.get(key)
        if existing is not None and existing.state != "outcome_unknown":
            return VoiceDecision("in_flight", task.task_id, existing.state, existing)
        gate = self._gate(task, as_of)
        if isinstance(gate, tuple):
            return VoiceDecision(gate[0], task.task_id, gate[1], existing)
        request = VoiceCallRequest(
            idempotency_key=key,
            task_id=task.task_id,
            lead_id=task.lead_id,
            phone=task.phone,
            agent_id=self.agent_id,
            expires_at=gate,
            context=dict(context or {}),
        )
        if existing is not None:
            return self._resolve_unknown(existing, request, as_of, before_send)
        attempt = VoiceAttempt(
            idempotency_key=key,
            task_id=task.task_id,
            lead_id=task.lead_id,
            provider=self.provider.name,
            phone=task.phone,
            state="outcome_unknown",
            created_at=as_of,
            updated_at=as_of,
            expires_at=gate,
        )
        if before_send is not None:
            before_send(replace(attempt))
        self.attempts[key] = attempt
        return self._apply(attempt, self.provider.create_call(request), as_of)

    def _resolve_unknown(
        self,
        attempt: VoiceAttempt,
        request: VoiceCallRequest,
        as_of: datetime,
        before_send: Callable[[VoiceAttempt], None] | None = None,
    ) -> VoiceDecision:
        if not self.provider.native_idempotency and not attempt.confirmed_absent:
            try:
                found = self.provider.lookup(attempt.idempotency_key)
            except LookupUnsupported:
                attempt.detail = "provider cannot look up by key; not redialled"
                attempt.updated_at = as_of
                return VoiceDecision("needs_review", attempt.task_id, attempt.detail, attempt)
            if found is not None:
                self._apply(attempt, found, as_of)
                return VoiceDecision("adopted", attempt.task_id, attempt.state, attempt)
        # native key (a duplicate is refused by the provider) or looked up and not found
        if before_send is not None:
            before_send(
                replace(
                    attempt, sends=attempt.sends + 1, expires_at=request.expires_at,
                    updated_at=as_of, confirmed_absent=False,
                )
            )  # fmt: skip
        attempt.sends += 1
        attempt.expires_at = request.expires_at
        attempt.confirmed_absent = False
        return self._apply(attempt, self.provider.create_call(request), as_of)

    def _apply(self, attempt: VoiceAttempt, result: CreateResult, as_of: datetime) -> VoiceDecision:
        attempt.updated_at = as_of
        attempt.detail = result.detail
        if result.provider_call_id:
            attempt.provider_call_id = result.provider_call_id
        if result.provider_status:
            attempt.provider_status = result.provider_status
        if result.status == "rejected":
            attempt.state = "rejected"
            return VoiceDecision("rejected", attempt.task_id, result.detail, attempt)
        if result.status == "unknown":
            attempt.state = "outcome_unknown"
            return VoiceDecision("outcome_unknown", attempt.task_id, result.detail, attempt)
        state = PROVIDER_STATES.get((result.provider_status or "").casefold(), "queued")
        attempt.state = state
        reason = "already created at provider" if result.status == "duplicate" else state
        return VoiceDecision("created", attempt.task_id, reason, attempt)

    # -- status from webhooks / polling -----------------------------------------
    def record_status(
        self, idempotency_key: str, provider_status: str, at: datetime, call_id: str | None = None
    ) -> VoiceAttempt:
        """Move an attempt by a provider status. Final states never move back, so a late,
        out-of-order `IN_PROGRESS` after `COMPLETED` changes nothing."""
        return apply_status(self.attempts[idempotency_key], provider_status, at, call_id)


def apply_status(
    attempt: VoiceAttempt, provider_status: str, at: datetime, call_id: str | None = None
) -> VoiceAttempt:
    """Move one attempt by a provider status (webhook or poll); final states stick."""
    if call_id:
        attempt.provider_call_id = call_id
    state = PROVIDER_STATES.get(provider_status.casefold())
    if state is None:
        attempt.detail = f"unmapped provider status {provider_status!r}"
    elif attempt.state not in FINAL_STATES:
        attempt.state = state
        attempt.provider_status = provider_status
    attempt.updated_at = at
    return attempt


RESOLUTIONS = ("not_placed", "adopt")


class ResolveConflict(Exception):
    """The attempt is not (or no longer) waiting for a person: it has an answer, or a send
    is claimed right now."""


def resolve_unknown(
    attempt: VoiceAttempt,
    resolution: str,
    at: datetime,
    note: str,
    call_id: str | None = None,
    provider_status: str | None = None,
) -> VoiceAttempt:
    """A person's answer for an `outcome_unknown` attempt, after checking the provider's
    dashboard (the lab could not: no native key, no lookup by key).

    - `not_placed`: no call exists for this key. The attempt stays `outcome_unknown` but is
      marked `confirmed_absent`, so the next dispatch re-sends through every gate (task
      still CALL, lead not stopped, DNC, calling hours) without a lookup.
    - `adopt`: the call exists; `call_id` is required and the state comes from
      `provider_status` (default `queued`: the outcome arrives later by webhook or poll).

    `note` (who checked, what they saw) is required and kept in `detail`. Raises
    `ResolveConflict` when the attempt is not `outcome_unknown`, `ValueError` for a request
    that does not make sense."""
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("at must be timezone-aware")
    note = note.strip()
    if not note:
        raise ValueError("note required: who checked the provider and what they found")
    if resolution not in RESOLUTIONS:
        raise ValueError(f"resolution must be one of {RESOLUTIONS}")
    if attempt.state != "outcome_unknown":
        raise ResolveConflict(f"attempt is {attempt.state}, not outcome_unknown")
    if resolution == "not_placed":
        if call_id or provider_status:
            raise ValueError("not_placed takes no call_id or provider_status")
        attempt.confirmed_absent = True
        attempt.detail = f"not placed (checked by a person): {note}"
    else:
        if not call_id or not call_id.strip():
            raise ValueError("adopt needs the provider's call_id")
        state = PROVIDER_STATES.get((provider_status or "queued").casefold())
        if state is None:
            raise ValueError(f"unmapped provider_status {provider_status!r}")
        attempt.provider_call_id = call_id.strip()
        attempt.provider_status = provider_status
        attempt.state = state
        attempt.confirmed_absent = False
        attempt.detail = f"adopted by a person: {note}"
    attempt.updated_at = at
    return attempt


@dataclass
class FakeVoiceProvider:
    """Offline provider for tests. `script` holds the next create answers ('ok', 'reject',
    'unknown_sent' = timed out after the call was created, 'unknown_lost' = timed out and
    nothing was created). `placed` counts real calls per number."""

    name: str = "fake"
    native_idempotency: bool = True
    can_lookup: bool = False
    script: list[str] = field(default_factory=list)
    calls: dict[str, CreateResult] = field(default_factory=dict)  # key -> created call
    placed: dict[str, int] = field(default_factory=dict)
    requests: list[VoiceCallRequest] = field(default_factory=list)

    def create_call(self, request: VoiceCallRequest) -> CreateResult:
        self.requests.append(request)
        step = self.script.pop(0) if self.script else "ok"
        if step == "reject":
            return CreateResult("rejected", http_status=422, detail="invalid contact_phone")
        if step == "unknown_lost":
            return CreateResult("unknown", detail="timeout")
        key = request.idempotency_key
        if key in self.calls and self.native_idempotency:
            return CreateResult("duplicate", http_status=409, detail="idempotency key reused")
        call = CreateResult(
            "accepted", f"call_{len(self.requests)}", "PENDING", http_status=202, detail=""
        )
        self.calls[key] = call
        self.placed[request.phone] = self.placed.get(request.phone, 0) + 1
        if step == "unknown_sent":
            return CreateResult("unknown", detail="timeout")
        return call

    def lookup(self, idempotency_key: str) -> CreateResult | None:
        if not self.can_lookup:
            raise LookupUnsupported(self.name)
        found = self.calls.get(idempotency_key)
        return replace(found, status="duplicate") if found else None


__all__ = [
    "ATTEMPT_STATES",
    "CreateResult",
    "FakeVoiceProvider",
    "LookupUnsupported",
    "RESOLUTIONS",
    "ResolveConflict",
    "VoiceAttempt",
    "VoiceCallRequest",
    "VoiceDecision",
    "VoiceDispatcher",
    "VoiceProvider",
    "apply_status",
    "attempt_key",
    "resolve_unknown",
    "window_end",
]
