"""Rep dispositions from Aircall call tags -> the call task's outcome.

Aircall has no disposition enum: reps tag the call with whatever tags the account defines,
and `call.tagged` (or `call.ended`, when the call was tagged during it) carries the call with
its `tags`. The dialer queue held only the number, so the call joins back to the lead
through `raw_digits` and the lab's own `PhoneMap`.

Webhook facts this module is built on (hookdeck/webhook-skills `aircall-webhooks`, read
2026-12-07; developer.aircall.io itself was unreachable from the run environment):
- envelope `{resource, event, timestamp, token, data}`; no signature header — `token` in
  the body equals the webhook's token and is compared in constant time;
- 5 s timeout, at-least-once and unordered delivery, retries and auto-disable after repeated
  failures — so the endpoint answers 200 for anything it has authenticated (also for
  payloads it cannot use), dedupes, and never depends on event order;
- `raw_digits` is the other party's number (`anonymous` when withheld).

Call object fields used for the rep check (`user`, `assigned_to`, `transferred_to`, `tags[]`
as `{id, name, ...}` with no tagger field) come from the typed `@leafwell/aircall-client`
0.0.8 `Call` interface (read 2026-12-11); `data.user` is the agent who took or made the call.

Rules:
- the outcome vocabulary is closed (`calls.tasks.OUTCOMES`) plus `callback`; account tags
  map onto it through `TagMap` (case-insensitive tag names); tags not in the map are
  ignored if a mapped tag is present, otherwise the call goes to `needs_review`;
- two mapped tags with different outcomes on one call -> `needs_review`, nothing applied;
- `callback` reschedules the task `callback_after` later (Aircall tags carry no time);
- a call whose number is not in the map, or is anonymous -> `unmatched`;
- a task that is already closed (meeting booked by e-mail, unsubscribed) -> `late`: the
  disposition is recorded but changes nothing;
- rep check (when the rep -> Aircall user map is configured): the call's `data.user.id`
  must be the Aircall user of the task's rep. A call made by another user (a colleague who
  rang the same number, a task reassigned since it was queued), a call without a user, or a
  rep with no Aircall user -> `needs_review`, nothing applied — another rep's tag never
  closes this rep's task;
- dedupe key = call id + event + ended_at + sorted tag ids: the same tags redelivered are a
  duplicate; a tag added later is a new delivery and is processed.
"""

from __future__ import annotations

import hmac
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from calls.queue import PhoneMap
from calls.tasks import OUTCOMES, TaskEngine, TransitionError

CALLBACK = "callback"
DISPOSITION_EVENTS = ("call.tagged", "call.ended")


class PayloadError(ValueError):
    """An authenticated payload the intake cannot use (reported, never retried)."""


def verify_token(payload_token: object, expected: str) -> bool:
    if not isinstance(payload_token, str) or not payload_token or not expected:
        return False
    return hmac.compare_digest(payload_token.encode(), expected.encode())


class TagMap:
    """Account tag name -> outcome. Values must be an outcome from `OUTCOMES` or `callback`."""

    def __init__(self, mapping: Mapping[str, str], callback_after: timedelta) -> None:
        if callback_after <= timedelta(0):
            raise ValueError("callback_after must be positive")
        self.callback_after = callback_after
        self.by_name: dict[str, str] = {}
        for name, outcome in mapping.items():
            if outcome not in OUTCOMES and outcome != CALLBACK:
                raise ValueError(f"tag {name!r} maps to unknown outcome {outcome!r}")
            key = name.strip().casefold()
            if not key:
                raise ValueError("empty tag name")
            if self.by_name.get(key, outcome) != outcome:
                raise ValueError(f"tag {name!r} maps to two outcomes")
            self.by_name[key] = outcome

    def resolve(self, tag_names: list[str]) -> tuple[set[str], list[str]]:
        mapped, unmapped = set(), []
        for name in tag_names:
            outcome = self.by_name.get(name.strip().casefold())
            if outcome is None:
                unmapped.append(name)
            else:
                mapped.add(outcome)
        return mapped, unmapped


@dataclass(frozen=True)
class TaggedCall:
    event: str
    call_id: int
    raw_digits: str | None
    at: datetime
    ended_at: int | None
    tags: tuple[tuple[str, str], ...]  # (id, name)
    user_id: int | None = None  # data.user.id: the Aircall agent on the call

    @property
    def key(self) -> str:
        ids = ",".join(sorted(tag_id for tag_id, _ in self.tags))
        return f"aircall:{self.call_id}:{self.event}:{self.ended_at}:{ids}"


def _unix(value: object, field: str) -> datetime:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise PayloadError(f"{field} must be a UNIX timestamp")
    return datetime.fromtimestamp(value, UTC)


def parse_aircall(payload: Mapping[str, Any]) -> TaggedCall | None:
    """The tagged call in an Aircall event, or `None` for an event this intake ignores."""
    event = payload.get("event")
    if event not in DISPOSITION_EVENTS:
        return None
    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise PayloadError("data must be an object")
    call_id = data.get("id")
    if isinstance(call_id, bool) or not isinstance(call_id, int):
        raise PayloadError("data.id must be an integer call id")
    ended_at = data.get("ended_at")
    at = _unix(ended_at, "data.ended_at") if ended_at is not None else None
    if at is None:
        at = _unix(payload.get("timestamp"), "timestamp")
    tags = []
    for tag in data.get("tags") or []:
        if not isinstance(tag, Mapping) or not str(tag.get("name") or "").strip():
            raise PayloadError("each tag needs a name")
        tags.append((str(tag.get("id", "")), str(tag["name"])))
    raw = data.get("raw_digits")
    user = data.get("user")
    if user is not None and not isinstance(user, Mapping):
        raise PayloadError("data.user must be an object")
    user_id = user.get("id") if user is not None else None
    if user_id is not None and (isinstance(user_id, bool) or not isinstance(user_id, int)):
        raise PayloadError("data.user.id must be an integer user id")
    return TaggedCall(
        event=event,
        call_id=call_id,
        raw_digits=raw if isinstance(raw, str) else None,
        at=at,
        ended_at=ended_at,
        tags=tuple(tags),
        user_id=user_id,
    )


def rep_mismatch(call: TaggedCall, rep_id: str, rep_users: Mapping[str, int]) -> str | None:
    """Why the call's agent is not the task's rep, or `None` when it is."""
    expected = rep_users.get(rep_id)
    if expected is None:
        return "task's rep has no Aircall user"
    if call.user_id is None:
        return "call has no user"
    if call.user_id != expected:
        return "call made by another user"
    return None


def apply_disposition(
    call: TaggedCall,
    tag_map: TagMap,
    engine: TaskEngine,
    phone_map: PhoneMap,
    rep_users: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Apply one tagged call to its task. Returns a JSON-safe result with `action`:
    applied, callback, no_tags, needs_review, unmatched, late.

    `rep_users` (rep id -> Aircall user id) turns the rep check on; `None` skips it."""
    base: dict[str, Any] = {"call_id": call.call_id, "event": call.event}
    names = [name for _, name in call.tags]
    if not names:
        return {**base, "action": "no_tags"}
    mapped, unmapped = tag_map.resolve(names)
    if not mapped:
        return {**base, "action": "needs_review", "reason": "no mapped tag", "tags": names}
    if len(mapped) > 1:
        return {
            **base,
            "action": "needs_review",
            "reason": "tags map to different outcomes",
            "outcomes": sorted(mapped),
        }
    outcome = mapped.pop()
    row = phone_map.lookup_number(call.raw_digits) if call.raw_digits else None
    if row is None:
        return {**base, "action": "unmatched", "outcome": outcome}
    base.update(lead_id=row.lead_id, task_id=row.task_id, outcome=outcome)
    if unmapped:
        base["ignored_tags"] = unmapped
    task = engine.tasks.get(row.task_id)
    if task is None:
        return {**base, "action": "unmatched", "reason": "mapped task not found"}
    if not task.is_open:
        return {**base, "action": "late", "task_state": task.state}
    if rep_users is not None:
        reason = rep_mismatch(call, task.rep_id, rep_users)
        if reason is not None:
            return {
                **base,
                "action": "needs_review",
                "reason": reason,
                "rep_id": task.rep_id,
                "call_user_id": call.user_id,
            }
    try:
        if outcome == CALLBACK:
            engine.schedule_callback(task.task_id, call.at, call.at + tag_map.callback_after)
            return {**base, "action": "callback", "task_state": task.state}
        hint = engine.complete(task.task_id, outcome, call.at)
    except TransitionError as exc:  # e.g. `callback` on a task already waiting for one
        return {**base, "action": "needs_review", "reason": str(exc)}
    return {**base, "action": "applied", "sequence_hint": hint, "task_state": task.state}
