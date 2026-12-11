"""Keep each rep's dialer queue equal to their open CALL tasks, joined back by phone.

Shapes follow Aircall's Power Dialer (one `dialer_campaign` per user): `GET
/v1/users/{id}/dialer_campaign/phone_numbers` lists entries under `numbers` with `id`,
`number`, `called`, `created_at`; `POST .../phone_numbers {phone_numbers: [...]}` adds;
`DELETE .../phone_numbers/{id}` removes one (research R6 2026-12-03, read from the
`aircall-api` 2.1.0 client — not run against a live account). An entry carries nothing but
the number, so the lab keeps its own `PhoneMap` (phone -> lead, task, rep).

`plan_queue_sync` is a pure diff of (open tasks, live queues, map) -> calls to make. It is
safe to run on every schedule tick: an add that failed is simply planned again next time,
because the plan is always computed against the queue as it is now, never against what an
earlier run believed it had sent.

Rules:
- a CALL task's phone sits in its owner's queue exactly once; a pending callback does not
  (the dialer would ring now), and is removed if present;
- a closed task (done / cancelled — meeting, stop, do-not-call) is removed from every queue;
- a task moved to another rep is removed from the old rep's queue and added to the new one;
- one phone on two open tasks of different leads (a shared switchboard) is queued for
  neither and returned as a conflict for review — an outcome on that call could not be
  attributed;
- an entry the rep's dialer already `called` is left in place and not re-added: the outcome
  is pending (webhook or disposition), and adding it again would ring the lead twice;
- duplicate entries of one number in one queue are trimmed to the oldest;
- entries the lab did not put there (no map row, or an unparsable number) are `foreign`:
  reported, never deleted — a rep may have added them by hand. A number that has a map
  row is lab-managed in every rep's queue;
- with `hours` (`calls.hours.CallingHours`), a CALL task whose lead may not be rung now
  (outside the window in the lead's local time, or a zone that cannot be known) is not
  added; it is reported in `held` (task id -> reason) and a lab entry of it is removed
  with that reason. The next tick inside the window adds it again;
- map rows are never deleted by the sync: a late `call.tagged` for a closed task still
  joins back to its lead. A new task for the same phone overwrites the row.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

from calls.hours import CallingHours
from calls.phone import normalise_phone
from calls.tasks import CallTask


@dataclass(frozen=True)
class QueueEntry:
    entry_id: int
    number: str
    called: bool
    created_at: datetime


@dataclass(frozen=True)
class MapRow:
    lead_id: str
    task_id: str
    rep_id: str
    queued_at: datetime


class PhoneMap:
    """phone (E.164) -> the lead / task / rep the lab queued it for."""

    def __init__(self) -> None:
        self.rows: dict[str, MapRow] = {}

    def get(self, phone: str) -> MapRow | None:
        return self.rows.get(phone)

    def lookup_number(self, raw: str) -> MapRow | None:
        """Join a call's raw number (e.g. Aircall `raw_digits`) back to the lead."""
        phone = normalise_phone(raw)
        return self.rows.get(phone) if phone else None

    def apply(self, plan: QueuePlan) -> None:
        """Write the plan's map changes. Call only after the vendor calls succeeded."""
        for phone, row in plan.map_upserts.items():
            self.rows[phone] = row


@dataclass(frozen=True)
class Removal:
    rep_id: str
    entry_id: int
    phone: str | None
    reason: str


@dataclass
class QueuePlan:
    add: dict[str, list[str]] = field(default_factory=dict)
    remove: list[Removal] = field(default_factory=list)
    map_upserts: dict[str, MapRow] = field(default_factory=dict)
    conflicts: dict[str, list[str]] = field(default_factory=dict)
    awaiting_outcome: list[str] = field(default_factory=list)
    foreign: list[tuple[str, int, str]] = field(default_factory=list)
    held: dict[str, str] = field(default_factory=dict)  # task id -> calling-hours reason

    @property
    def is_empty(self) -> bool:
        return not (self.add or self.remove or self.map_upserts)


def plan_queue_sync(
    tasks: Iterable[CallTask],
    queues: Mapping[str, Iterable[QueueEntry]],
    phone_map: PhoneMap,
    as_of: datetime,
    hours: CallingHours | None = None,
) -> QueuePlan:
    """Diff open CALL tasks against the reps' live queues. `queues` must hold every rep
    that has an open task or a mapped entry; a rep missing from it is treated as an empty
    queue for adds, and its entries cannot be removed this run."""
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    plan = QueuePlan()
    tasks = list(tasks)

    # Which open task wants which phone; a phone shared by two leads is a conflict.
    by_phone: dict[str, list[CallTask]] = {}
    for t in tasks:
        if t.is_open:
            by_phone.setdefault(t.phone, []).append(t)
    wanted: dict[str, CallTask] = {}  # phone -> CALL task that should be queued
    held: dict[str, str] = {}  # phone -> why its CALL task may not be rung now
    for phone, owners in by_phone.items():
        leads = sorted({t.lead_id for t in owners})
        if len(leads) > 1:
            plan.conflicts[phone] = leads
            continue
        call = [t for t in owners if t.state == "call"]
        if call:
            reason = hours.hold_reason(phone, call[0].timezone, as_of) if hours else None
            if reason is None:
                wanted[phone] = call[0]
            else:
                held[phone] = reason
                plan.held[call[0].task_id] = reason

    present: set[tuple[str, str]] = set()  # (rep, phone) kept in a queue
    for rep_id in sorted(queues):
        seen: set[str] = set()
        for entry in sorted(queues[rep_id], key=lambda e: (e.created_at, e.entry_id)):
            phone = normalise_phone(entry.number)
            task = wanted.get(phone) if phone else None
            mine = task is not None and task.rep_id == rep_id
            if phone is None or (phone_map.get(phone) is None and not mine):
                plan.foreign.append((rep_id, entry.entry_id, entry.number))
                continue
            if phone in seen:
                plan.remove.append(Removal(rep_id, entry.entry_id, phone, "duplicate_entry"))
                continue
            seen.add(phone)
            if mine:
                present.add((rep_id, phone))
                if entry.called:
                    plan.awaiting_outcome.append(task.task_id)
                row = phone_map.get(phone)
                if row is None or row.task_id != task.task_id or row.rep_id != rep_id:
                    plan.map_upserts[phone] = MapRow(
                        task.lead_id, task.task_id, rep_id, entry.created_at
                    )
                continue
            if phone in plan.conflicts:
                reason = "shared_phone"
            elif phone in held:
                reason = held[phone]
            elif task is not None:
                reason = "reassigned"
            elif any(t.state == "callback" for t in by_phone.get(phone, [])):
                reason = "callback_pending"
            else:
                reason = "task_closed"
            plan.remove.append(Removal(rep_id, entry.entry_id, phone, reason))

    for phone, task in sorted(wanted.items()):
        if (task.rep_id, phone) in present:
            continue
        plan.add.setdefault(task.rep_id, []).append(phone)
        plan.map_upserts[phone] = MapRow(task.lead_id, task.task_id, task.rep_id, as_of)
    return plan
