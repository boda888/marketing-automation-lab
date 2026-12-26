"""Optional, leased hold on the e-mail step while a call task is open.

A call task never gates the sequence (see `calls.tasks`). Some teams still want the next
e-mail not to cross the call ("I just left you a voicemail" followed by step 3 an hour
later). This module plans that hold so that it can never become a stall:

- **Opt-in per campaign, with a lease.** A hold is a vendor-side pause that ends by itself
  when the lease runs out (default two days), whether or not anyone logged an outcome.
- **Only where the vendor can pause one lead.** Smartlead pauses a lead in one campaign and
  resumes it with an optional delay; lemlist pauses / starts a lead, and the campaign is
  always sent (without it the call may act on every campaign the lead is in). Instantly has
  no per-lead pause in its API, so a hold there degrades to `continue` with a reason
  instead of a fake pause (research R6 2026-12-13).
- **Outcome decides the end.** The rep's outcome hint from `calls.tasks.OUTCOMES` maps to
  `resume` (no answer, voicemail, connected, wrong number…) or `stop` (meeting, not
  interested, do-not-call). A task cancelled by a stop fact (unsubscribe, hard bounce,
  booked meeting) ends the hold with no vendor call: the sequencer already stopped the lead
  and a resume would undo that.
- **Reconcile never resumes what it does not own.** A lead the vendor reports as paused is
  resumed only when this lab paused it and its hold is over; a pause with no hold record (a
  human paused it in the UI) is reported as `foreign` and left alone.

Everything here is pure planning: `build_request` returns method / path / query / body for
the sequencer adapter (project 06) to send; nothing is sent from this module.

`HoldBook` is the unit of work around the planner: the holds by sequence ref plus the
vendor requests queued by this change. `CallStore.holds()` / `engine_and_holds()` write
both in the same SQLite transaction as the task change (a transactional outbox), so a
crash can never leave a task opened with its pause lost, or a hold ended with its resume
lost; a separate relay claims and sends the queued requests (`CallStore.claim_hold_actions`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from calls.tasks import OUTCOMES

# Which vendors can pause a single lead through the API (R6 2026-12-13).
LEAD_PAUSE = {"smartlead": True, "lemlist": True, "instantly": False}
VENDORS = tuple(LEAD_PAUSE)

HOLD_STATES = ("held", "released", "stopped")
ACTIONS = ("pause", "resume", "stop", "none")

# Instantly `lt_interest_status` codes used for a campaign-scoped stop
# (@instantlyai/cli 0.3.0: meeting_booked 2, not_interested -1).
INSTANTLY_STOP_STATUS = {"meeting": 2, "not_interested": -1, "do_not_call": -1}

# Vendor answers that say "not now" rather than "no": the request may or may not have
# landed, so the relay re-sends it (bounded by the outbox's max attempts).
RETRY_STATUSES = frozenset({408, 425, 429})


def relay_result(status_code: int | None) -> str:
    """Outbox result for the vendor's HTTP answer to a hold request.

    - 2xx -> `sent`;
    - no answer (timeout, connection error: `None`), 408 / 425 / 429 or 5xx -> `retry`
      (pause / resume / stop set a state, so a re-send is safe);
    - anything else (400 / 401 / 403 / 404 / 422 …) -> `failed`, a refusal for review:
      re-sending a request the vendor rejected, or with a broken credential, only burns
      attempts.
    """
    if status_code is None:
        return "retry"
    if not 100 <= status_code <= 599:
        raise ValueError(f"not an HTTP status code: {status_code}")
    if 200 <= status_code < 300:
        return "sent"
    if status_code >= 500 or status_code in RETRY_STATUSES:
        return "retry"
    return "failed"


@dataclass(frozen=True)
class SequenceRef:
    """The lead as the sequencer knows it: vendor, campaign id and the vendor's lead id."""

    vendor: str
    campaign_id: str
    lead_id: str

    def __post_init__(self) -> None:
        if self.vendor not in LEAD_PAUSE:
            raise ValueError(f"unknown sequencer {self.vendor!r}; expected one of {VENDORS}")
        if not str(self.campaign_id).strip() or not str(self.lead_id).strip():
            raise ValueError("campaign_id and lead_id are required (never guessed)")


@dataclass(frozen=True)
class Hold:
    task_id: str
    ref: SequenceRef
    paused_at: datetime
    expires_at: datetime
    state: str = "held"
    ended_at: datetime | None = None
    end_reason: str | None = None


@dataclass(frozen=True)
class HoldAction:
    kind: str
    ref: SequenceRef
    reason: str
    resume_delay_days: int | None = None
    outcome: str | None = None


@dataclass(frozen=True)
class HoldReconcile:
    resume: tuple[HoldAction, ...]
    foreign: tuple[SequenceRef, ...]
    missing: tuple[Hold, ...]


@dataclass(frozen=True)
class OutboxItem:
    """One vendor request queued by a hold change, sent later by a relay.

    `state`: `pending` (not yet confirmed by the vendor; re-sent after a timeout, which is
    safe because pause / resume / stop set a state rather than add one), `sent` (the vendor
    answered 2xx) or `failed` (a definitive refusal, or too many unknown attempts: review).
    """

    id: int | None
    task_id: str
    kind: str
    ref: SequenceRef
    reason: str
    request: dict
    created_at: datetime
    state: str = "pending"
    attempts: int = 0
    last_error: str | None = None
    sent_at: datetime | None = None


class HoldBook:
    """Holds by sequence ref plus the vendor requests a change queued (not yet stored)."""

    def __init__(self, holds: Iterable[Hold] = ()) -> None:
        self.holds: dict[SequenceRef, Hold] = {h.ref: h for h in holds}
        self.queued: list[OutboxItem] = []

    def get(self, ref: SequenceRef) -> Hold | None:
        return self.holds.get(ref)

    def held_for_task(self, task_id: str) -> list[Hold]:
        """Holds still `held` for this task (one per vendor + campaign + lead)."""
        return sorted(
            (h for h in self.holds.values() if h.task_id == task_id and h.state == "held"),
            key=lambda h: (h.ref.vendor, h.ref.campaign_id, h.ref.lead_id),
        )

    def held(self) -> list[Hold]:
        return [h for h in self.holds.values() if h.state == "held"]

    def apply(self, hold: Hold | None, action: HoldAction, task_id: str, at: datetime) -> None:
        """Store the planner's answer: the hold (if any) and its vendor request (if any)."""
        if hold is not None:
            if hold.ref != action.ref:
                raise ValueError("hold and action refer to different sequence refs")
            self.holds[hold.ref] = hold
        request = build_request(action)
        if request is not None:
            self.queued.append(
                OutboxItem(None, task_id, action.kind, action.ref, action.reason, request,
                           _aware(at))
            )  # fmt: skip


def _aware(at: datetime) -> datetime:
    if at.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return at


class HoldPlanner:
    """Plan pause / resume / stop for the e-mail step around one call task."""

    def __init__(
        self,
        lease: timedelta = timedelta(days=2),
        resume_delay_days: int = 0,
        enabled_campaigns: Iterable[str] | None = None,
    ) -> None:
        if lease <= timedelta(0):
            raise ValueError("lease must be positive: a hold without an end is a stall")
        if resume_delay_days < 0:
            raise ValueError("resume_delay_days must be >= 0")
        self.lease = lease
        self.resume_delay_days = resume_delay_days
        # None = every campaign; an explicit set keeps holds opt-in per campaign.
        self.enabled = None if enabled_campaigns is None else frozenset(enabled_campaigns)

    def on_task_open(
        self, task_id: str, ref: SequenceRef, now: datetime, existing: Hold | None = None
    ) -> tuple[Hold | None, HoldAction]:
        now = _aware(now)
        if self.enabled is not None and ref.campaign_id not in self.enabled:
            return existing, HoldAction("none", ref, "hold_not_enabled_for_campaign")
        if not LEAD_PAUSE[ref.vendor]:
            return existing, HoldAction("none", ref, "vendor_has_no_lead_pause")
        if existing is not None and existing.state == "held" and existing.ref == ref:
            return existing, HoldAction("none", ref, "already_held")
        hold = Hold(task_id, ref, now, now + self.lease)
        return hold, HoldAction("pause", ref, "call_task_open")

    def on_outcome(
        self, hold: Hold | None, ref: SequenceRef, outcome: str, now: datetime
    ) -> tuple[Hold | None, HoldAction]:
        now = _aware(now)
        if outcome not in OUTCOMES:
            raise ValueError(f"unknown outcome {outcome!r}; expected one of {tuple(OUTCOMES)}")
        if OUTCOMES[outcome] == "stop":
            ended = _end(hold, "stopped", now, f"outcome_{outcome}")
            return ended, HoldAction("stop", ref, f"outcome_{outcome}", outcome=outcome)
        if hold is None or hold.state != "held":
            return hold, HoldAction("none", ref, "not_held", outcome=outcome)
        ended = _end(hold, "released", now, f"outcome_{outcome}")
        # Only Smartlead's resume takes a delay; lemlist's /leads/start resumes now.
        delay = self.resume_delay_days if ref.vendor == "smartlead" else 0
        action = HoldAction(
            "resume", ref, f"outcome_{outcome}", resume_delay_days=delay, outcome=outcome
        )
        return ended, action

    def on_task_cancelled(self, hold: Hold | None, now: datetime) -> Hold | None:
        """A stop fact cancelled the task: the sequencer stopped the lead itself."""
        return _end(hold, "stopped", _aware(now), "task_cancelled_by_stop_fact")

    def expire(self, holds: Iterable[Hold], now: datetime) -> list[tuple[Hold, HoldAction]]:
        """Holds whose lease ran out: release them and resume the e-mail step now."""
        now = _aware(now)
        out = []
        for hold in holds:
            if hold.state == "held" and hold.expires_at <= now:
                ended = _end(hold, "released", now, "lease_expired")
                out.append((ended, HoldAction("resume", hold.ref, "lease_expired", 0)))
        return out

    def reconcile(
        self, paused: Iterable[SequenceRef], holds: Mapping[SequenceRef, Hold], now: datetime
    ) -> HoldReconcile:
        """Compare the vendor's paused leads (e.g. Smartlead status PAUSED) with our holds.

        - paused + our hold released (or held past its lease) -> resume: a resume that was
          planned but never reached the vendor, or a lease nobody expired;
        - paused + our hold stopped -> left alone (pausing is how lemlist keeps a meeting
          lead stopped);
        - paused + no hold of ours -> `foreign`, reported, never resumed;
        - our hold `held` but the vendor does not report it paused -> `missing` (the pause
          never landed, or someone resumed it by hand).
        """
        now = _aware(now)
        paused_set = set(paused)
        resume: list[HoldAction] = []
        foreign: list[SequenceRef] = []
        for ref in sorted(paused_set, key=lambda r: (r.vendor, r.campaign_id, r.lead_id)):
            hold = holds.get(ref)
            if hold is None:
                foreign.append(ref)
            elif hold.state == "released":
                resume.append(HoldAction("resume", ref, "resume_not_applied", 0))
            elif hold.state == "held" and hold.expires_at <= now:
                resume.append(HoldAction("resume", ref, "lease_expired", 0))
        missing = [
            h
            for ref, h in sorted(
                holds.items(), key=lambda kv: (kv[0].vendor, kv[0].campaign_id, kv[0].lead_id)
            )
            if h.state == "held" and ref not in paused_set
        ]
        return HoldReconcile(tuple(resume), tuple(foreign), tuple(missing))


def end_task_holds(
    planner: HoldPlanner, book: HoldBook, task_id: str, outcome: str, at: datetime
) -> list[dict]:
    """End every hold this task ever placed with its outcome, in `book` (the caller's
    transaction writes it). Released holds are included: a meeting heard after the lease
    ran out (or after a weaker outcome resumed the lead) must still stop the lead in that
    campaign. Returns one JSON-safe row per hold, sorted by vendor / campaign / lead."""
    out: list[dict] = []
    for hold in sorted(
        (h for h in book.holds.values() if h.task_id == task_id),
        key=lambda h: (h.ref.vendor, h.ref.campaign_id, h.ref.lead_id),
    ):
        ended, action = planner.on_outcome(hold, hold.ref, outcome, at)
        book.apply(ended, action, task_id, at)
        out.append(
            {"vendor": hold.ref.vendor, "campaign_id": hold.ref.campaign_id,
             "action": action.kind, "reason": action.reason}
        )  # fmt: skip
    return out


def _end(hold: Hold | None, state: str, now: datetime, reason: str) -> Hold | None:
    if hold is None or hold.state != "held":
        return hold
    return replace(hold, state=state, ended_at=now, end_reason=reason)


def build_request(action: HoldAction) -> dict | None:
    """Method / path / query / body for the vendor call; None when nothing is sent.

    Auth and base URL belong to the sequencer adapter (project 06): Smartlead
    `server.smartlead.ai/api/v1` with `api_key` query, lemlist `api.lemlist.com/api` basic
    auth, Instantly `api.instantly.ai/api/v2` bearer.
    """
    if action.kind == "none":
        return None
    ref = action.ref
    vendor, campaign, lead = ref.vendor, ref.campaign_id, ref.lead_id
    if vendor == "smartlead":
        base = f"/campaigns/{campaign}/leads/{lead}"
        if action.kind == "pause":
            return {"method": "POST", "path": f"{base}/pause", "query": {}, "body": None}
        if action.kind == "resume":
            body = None
            if action.resume_delay_days:
                body = {"resume_lead_with_delay_days": action.resume_delay_days}
            return {"method": "POST", "path": f"{base}/resume", "query": {}, "body": body}
        # Per-campaign stop; the global /leads/{id}/unsubscribe is suppression (06), not this.
        return {"method": "POST", "path": f"{base}/unsubscribe", "query": {}, "body": None}
    if vendor == "lemlist":
        query = {"campaignId": campaign}
        if action.kind == "pause":
            return {"method": "POST", "path": f"/leads/pause/{lead}", "query": query, "body": None}
        if action.kind == "resume":
            if action.resume_delay_days:
                raise ValueError("lemlist /leads/start has no resume delay; schedule it instead")
            return {"method": "POST", "path": f"/leads/start/{lead}", "query": query, "body": None}
        if action.outcome == "meeting":
            # Keep the lead paused in this campaign: pausing is the stop that keeps history.
            return {"method": "POST", "path": f"/leads/pause/{lead}", "query": query, "body": None}
        return {
            "method": "POST",
            "path": f"/campaigns/{campaign}/leads/{lead}/notinterested",
            "query": {},
            "body": None,
        }
    # instantly: no per-lead pause or resume exists; only a stop is ever built.
    if action.kind != "stop":
        raise ValueError("Instantly has no per-lead pause / resume; a hold there is 'none'")
    status = INSTANTLY_STOP_STATUS.get(action.outcome or "")
    if status is None:
        raise ValueError(f"no Instantly stop status for outcome {action.outcome!r}")
    return {
        "method": "PATCH",
        "path": f"/leads/{lead}",
        "query": {},
        "body": {"lt_interest_status": status},
    }
