"""SQLite persistence for `TaskEngine` and `PhoneMap`, one write transaction per unit of work.

Without it a restart forgets which webhook events were already seen (a redelivered
"interested" reply would open a second task), which leads are stopped (an unsubscribed lead
could be called again) and which phone belongs to which lead (a disposition arriving after
the restart could not be joined back). The engine's rules stay in code; only state is stored.

Use:

    store = CallStore("calls.db")
    with store.engine() as engine:          # BEGIN IMMEDIATE ... COMMIT
        decision = engine.ingest(event, lead)
    with store.phone_map() as phone_map:     # after the vendor calls succeeded
        phone_map.apply(plan)

- Each `with` block is one SQLite write transaction started with `BEGIN IMMEDIATE`, so two
  processes (an n8n webhook call and the schedule's queue sync) never interleave a
  read-modify-write: the second waits up to `busy_timeout` seconds, then raises
  `sqlite3.OperationalError` instead of writing over the first.
- If the block raises, nothing is written: the transaction is rolled back and the
  in-memory objects handed out are discarded.
- Only rows that changed are written (tasks compared by their serialised form); seen event
  keys are insert-only and stops are never lifted, so a replay through the store is still
  a no-op.
- `prune_events(as_of)` drops stored open / click / visit events older than the trigger
  window (they can no longer count towards a trigger); seen keys are kept, so a very late
  redelivery is still recognised.

AI voice attempts (`dispatch_voice`) are written *before* the create request leaves, as
`outcome_unknown` with a short claim lease, in their own committed transaction; the answer
is written in a second one. A crash between the two leaves an `outcome_unknown` row, which
the next dispatch resolves the safe way (native key re-send, lookup, or needs_review) instead
of dialling blind. A live claim makes a second process answer `in_flight` without sending.
The claim is a compare-and-set on the whole stored row, so a webhook status or a person's
resolution (`resolve_voice_attempt`) written after a dispatch read the row also makes that
dispatch answer `in_flight` instead of sending over it.

E-mail holds (`calls.hold`) live in `email_holds`, one row per vendor + campaign + lead;
the vendor request each hold change needs goes into `hold_outbox` in the same transaction
(`engine_and_holds()` also covers the task change). A relay claims the oldest pending
request per lead (`claim_hold_actions`) and records the vendor's answer
(`finish_hold_action`); nothing here calls a vendor.

The whole state is loaded per transaction. That is fine for thousands of leads; beyond that
the engine needs per-lead loading, which it does not have yet.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from calls.consent import ConsentRecord, merge_consent, withdraw
from calls.hold import (
    Hold,
    HoldBook,
    HoldPlanner,
    HoldReconcile,
    OutboxItem,
    SequenceRef,
    end_task_holds,
)
from calls.queue import MapRow, PhoneMap
from calls.tasks import OUTCOMES, CallTask, EngagementEvent, TaskEngine, TriggerRules
from calls.voice import (
    ResolveConflict,
    VoiceAttempt,
    VoiceDecision,
    VoiceDispatcher,
    apply_status,
    attempt_key,
    resolve_unknown,
)
from calls.voice_intake import (
    AWAIT_CALL_ID,
    CALL_ID_ONLY_EVENTS,
    MATCHABLE_STATES,
    EndReasonMap,
    SummaryMap,
    VoiceCallEvent,
    apply_voice_event,
    match_attempt,
)

DEFAULT_CLAIM = timedelta(minutes=2)  # longer than any create-call timeout
HOLD_RESULTS = ("sent", "retry", "failed")
DEFAULT_MAX_HOLD_ATTEMPTS = 5


class ClaimLost(RuntimeError):
    """Another process claimed this voice attempt first; nothing was sent."""


SCHEMA = """
CREATE TABLE IF NOT EXISTS call_tasks (
    task_id TEXT PRIMARY KEY,
    lead_id TEXT NOT NULL,
    state   TEXT NOT NULL,
    doc     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS call_tasks_lead ON call_tasks (lead_id);
CREATE TABLE IF NOT EXISTS seen_events (
    source   TEXT NOT NULL,
    event_id TEXT NOT NULL,
    PRIMARY KEY (source, event_id)
);
CREATE TABLE IF NOT EXISTS lead_events (
    source      TEXT NOT NULL,
    event_id    TEXT NOT NULL,
    lead_id     TEXT NOT NULL,
    kind        TEXT NOT NULL,
    at          TEXT NOT NULL,
    campaign    TEXT,
    reply_class TEXT,
    url         TEXT,
    PRIMARY KEY (source, event_id)
);
CREATE INDEX IF NOT EXISTS lead_events_lead ON lead_events (lead_id, at);
CREATE TABLE IF NOT EXISTS stopped_leads (
    lead_id TEXT PRIMARY KEY,
    reason  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS phone_map (
    phone     TEXT PRIMARY KEY,
    lead_id   TEXT NOT NULL,
    task_id   TEXT NOT NULL,
    rep_id    TEXT NOT NULL,
    queued_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS voice_attempts (
    idempotency_key TEXT PRIMARY KEY,
    task_id         TEXT NOT NULL,
    lead_id         TEXT NOT NULL,
    state           TEXT NOT NULL,
    sends           INTEGER NOT NULL,
    claim_until     REAL,
    doc             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS voice_attempts_task ON voice_attempts (task_id);
CREATE INDEX IF NOT EXISTS voice_attempts_state ON voice_attempts (state);
CREATE TABLE IF NOT EXISTS email_holds (
    vendor      TEXT NOT NULL,
    campaign_id TEXT NOT NULL,
    lead_id     TEXT NOT NULL,
    task_id     TEXT NOT NULL,
    state       TEXT NOT NULL,
    paused_at   TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    ended_at    TEXT,
    end_reason  TEXT,
    PRIMARY KEY (vendor, campaign_id, lead_id)
);
CREATE INDEX IF NOT EXISTS email_holds_task ON email_holds (task_id);
CREATE TABLE IF NOT EXISTS hold_outbox (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    vendor      TEXT NOT NULL,
    campaign_id TEXT NOT NULL,
    lead_id     TEXT NOT NULL,
    task_id     TEXT NOT NULL,
    kind        TEXT NOT NULL,
    reason      TEXT NOT NULL,
    request     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    state       TEXT NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    claim_until REAL,
    last_error  TEXT,
    sent_at     TEXT
);
CREATE INDEX IF NOT EXISTS hold_outbox_state ON hold_outbox (state, id);
CREATE TABLE IF NOT EXISTS processed_keys (
    key    TEXT PRIMARY KEY,
    result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lead_consent (
    lead_id TEXT PRIMARY KEY,
    doc     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deferred_voice_events (
    key         TEXT PRIMARY KEY,
    doc         TEXT NOT NULL,
    deferred_at TEXT NOT NULL,
    tries       INTEGER NOT NULL DEFAULT 1
);
"""


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def task_to_doc(task: CallTask) -> str:
    return json.dumps(
        {
            "task_id": task.task_id,
            "lead_id": task.lead_id,
            "rep_id": task.rep_id,
            "phone": task.phone,
            "campaign": task.campaign,
            "state": task.state,
            "created_at": _iso(task.created_at),
            "reason": task.reason,
            "evidence": [list(e) for e in task.evidence],
            "attempts": task.attempts,
            "callback_at": _iso(task.callback_at),
            "outcome": task.outcome,
            "closed_at": _iso(task.closed_at),
            "history": [[_iso(at), a, b, note] for at, a, b, note in task.history],
            "timezone": task.timezone,
        },
        sort_keys=True,
    )


def task_from_doc(doc: str) -> CallTask:
    d = json.loads(doc)
    return CallTask(
        task_id=d["task_id"],
        lead_id=d["lead_id"],
        rep_id=d["rep_id"],
        phone=d["phone"],
        campaign=d["campaign"],
        state=d["state"],
        created_at=datetime.fromisoformat(d["created_at"]),
        reason=d["reason"],
        evidence=[tuple(e) for e in d["evidence"]],
        attempts=d["attempts"],
        callback_at=_dt(d["callback_at"]),
        outcome=d["outcome"],
        closed_at=_dt(d["closed_at"]),
        history=[(datetime.fromisoformat(at), a, b, note) for at, a, b, note in d["history"]],
        timezone=d.get("timezone"),  # rows written before 0.0.8 have none
    )


def attempt_to_doc(attempt: VoiceAttempt) -> str:
    extra: dict = {"confirmed_absent": True} if attempt.confirmed_absent else {}
    if attempt.call_id is not None:
        extra["call_id"] = attempt.call_id
    if attempt.end_reason is not None:
        extra["end_reason"] = attempt.end_reason
    if attempt.escalation_reason is not None:
        extra["escalation_reason"] = attempt.escalation_reason
    return json.dumps(
        {
            **extra,
            "idempotency_key": attempt.idempotency_key,
            "task_id": attempt.task_id,
            "lead_id": attempt.lead_id,
            "provider": attempt.provider,
            "phone": attempt.phone,
            "state": attempt.state,
            "created_at": _iso(attempt.created_at),
            "updated_at": _iso(attempt.updated_at),
            "expires_at": _iso(attempt.expires_at),
            "provider_call_id": attempt.provider_call_id,
            "provider_status": attempt.provider_status,
            "sends": attempt.sends,
            "detail": attempt.detail,
        },
        sort_keys=True,
    )


def attempt_from_doc(doc: str) -> VoiceAttempt:
    d = json.loads(doc)
    return VoiceAttempt(
        idempotency_key=d["idempotency_key"],
        task_id=d["task_id"],
        lead_id=d["lead_id"],
        provider=d["provider"],
        phone=d["phone"],
        state=d["state"],
        created_at=datetime.fromisoformat(d["created_at"]),
        updated_at=datetime.fromisoformat(d["updated_at"]),
        expires_at=datetime.fromisoformat(d["expires_at"]),
        provider_call_id=d["provider_call_id"],
        provider_status=d["provider_status"],
        sends=d["sends"],
        detail=d["detail"],
        confirmed_absent=d.get("confirmed_absent", False),
        call_id=d.get("call_id"),
        end_reason=d.get("end_reason"),
        escalation_reason=d.get("escalation_reason"),
    )


def event_to_doc(event: VoiceCallEvent) -> str:
    return json.dumps(
        {
            "event": event.event,
            "call_id": event.call_id,
            "agent_id": event.agent_id,
            "number": event.number,
            "started_at": _iso(event.started_at),
            "at": _iso(event.at),
            "end_reason": event.end_reason,
            "escalation_reason": event.escalation_reason,
            "answers": dict(event.answers) if event.answers is not None else None,
        },
        sort_keys=True,
    )


def event_from_doc(doc: str) -> VoiceCallEvent:
    d = json.loads(doc)
    return VoiceCallEvent(
        event=d["event"],
        call_id=d["call_id"],
        agent_id=d["agent_id"],
        number=d["number"],
        started_at=datetime.fromisoformat(d["started_at"]),
        at=datetime.fromisoformat(d["at"]),
        end_reason=d.get("end_reason"),
        escalation_reason=d.get("escalation_reason"),
        answers=d.get("answers"),
    )


def consent_to_doc(record: ConsentRecord) -> str:
    return json.dumps(
        {
            "lead_id": record.lead_id,
            "phone": record.phone,
            "basis": record.basis,
            "evidence": record.evidence,
            "captured_at": record.captured_at.isoformat(),
            "source": record.source,
            "withdrawn_at": _iso(record.withdrawn_at),
            "withdrawal_evidence": record.withdrawal_evidence,
        },
        sort_keys=True,
    )


def consent_from_doc(doc: str) -> ConsentRecord:
    d = json.loads(doc)
    return ConsentRecord(
        lead_id=d["lead_id"],
        phone=d["phone"],
        basis=d["basis"],
        evidence=d["evidence"],
        captured_at=datetime.fromisoformat(d["captured_at"]),
        source=d["source"],
        withdrawn_at=_dt(d.get("withdrawn_at")),
        withdrawal_evidence=d.get("withdrawal_evidence"),
    )


class CallStore:
    """One SQLite file holding call tasks, seen events, stopped leads and the phone map."""

    def __init__(
        self,
        path: str | Path,
        rules: TriggerRules | None = None,
        *,
        busy_timeout: float = 10.0,
    ) -> None:
        self.path = str(path)
        self.rules = rules or TriggerRules()
        self._lock = threading.Lock()
        self._db = sqlite3.connect(
            self.path, timeout=busy_timeout, isolation_level=None, check_same_thread=False
        )
        if self.path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> CallStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    # -- engine --------------------------------------------------------------------
    def _load_engine(self, db: sqlite3.Connection) -> tuple[TaskEngine, dict[str, str]]:
        engine = TaskEngine(self.rules)
        snapshot: dict[str, str] = {}
        for task_id, doc in db.execute("SELECT task_id, doc FROM call_tasks"):
            engine.tasks[task_id] = task_from_doc(doc)
            snapshot[task_id] = doc
        engine._seen = set(db.execute("SELECT source, event_id FROM seen_events"))
        for row in db.execute(
            "SELECT source, event_id, lead_id, kind, at, campaign, reply_class, url "
            "FROM lead_events ORDER BY at, source, event_id"
        ):
            source, event_id, lead_id, kind, at, campaign, reply_class, url = row
            event = EngagementEvent(
                source, event_id, lead_id, kind, datetime.fromisoformat(at), campaign,
                reply_class, url,
            )  # fmt: skip
            engine._events.setdefault(lead_id, []).append(event)
        engine._stopped = dict(db.execute("SELECT lead_id, reason FROM stopped_leads"))
        return engine, snapshot

    def _save_engine(
        self,
        db: sqlite3.Connection,
        engine: TaskEngine,
        snapshot: dict[str, str],
        seen_before: set[tuple[str, str]],
        stopped_before: dict[str, str],
    ) -> None:
        for task_id, task in engine.tasks.items():
            doc = task_to_doc(task)
            if snapshot.get(task_id) != doc:
                db.execute(
                    "INSERT INTO call_tasks (task_id, lead_id, state, doc) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT (task_id) DO UPDATE SET "
                    "lead_id = excluded.lead_id, state = excluded.state, doc = excluded.doc",
                    (task_id, task.lead_id, task.state, doc),
                )
        new_keys = engine._seen - seen_before
        db.executemany(
            "INSERT OR IGNORE INTO seen_events (source, event_id) VALUES (?, ?)",
            sorted(new_keys),
        )
        db.executemany(
            "INSERT OR IGNORE INTO lead_events "
            "(source, event_id, lead_id, kind, at, campaign, reply_class, url) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (e.source, e.event_id, e.lead_id, e.kind, e.at.isoformat(), e.campaign,
                 e.reply_class, e.url)
                for events in engine._events.values()
                for e in events
                if e.key in new_keys
            ],
        )  # fmt: skip
        db.executemany(
            "INSERT INTO stopped_leads (lead_id, reason) VALUES (?, ?) "
            "ON CONFLICT (lead_id) DO UPDATE SET reason = excluded.reason",
            sorted(
                (lead, reason)
                for lead, reason in engine._stopped.items()
                if stopped_before.get(lead) != reason
            ),
        )

    @contextmanager
    def engine(self) -> Iterator[TaskEngine]:
        """Load the engine, let the caller ingest / complete / reassign, write the changes."""
        with self._write() as db:
            engine, snapshot = self._load_engine(db)
            seen_before = set(engine._seen)
            stopped_before = dict(engine._stopped)
            yield engine
            self._save_engine(db, engine, snapshot, seen_before, stopped_before)

    def once(
        self, key: str, apply: Callable[[TaskEngine, PhoneMap], dict[str, Any]]
    ) -> tuple[bool, dict[str, Any]]:
        """Run `apply(engine, phone_map)` once per `key`, in one transaction with its result.

        Returns `(True, result)` the first time; `(False, stored result)` for a key already
        processed (a redelivered webhook). The phone map is read-only here. If `apply`
        raises, nothing is written and the key stays unprocessed.
        """
        with self._write() as db:
            row = db.execute("SELECT result FROM processed_keys WHERE key = ?", (key,)).fetchone()
            if row:
                return False, json.loads(row[0])
            engine, snapshot = self._load_engine(db)
            seen_before = set(engine._seen)
            stopped_before = dict(engine._stopped)
            result = apply(engine, self._load_map(db))
            self._save_engine(db, engine, snapshot, seen_before, stopped_before)
            db.execute(
                "INSERT INTO processed_keys (key, result) VALUES (?, ?)",
                (key, json.dumps(result, sort_keys=True)),
            )
            return True, result

    def once_with_holds(
        self, key: str, apply: Callable[[TaskEngine, PhoneMap, HoldBook], dict[str, Any]]
    ) -> tuple[bool, dict[str, Any]]:
        """`once`, with the e-mail holds handed to `apply` in the same transaction: the
        task change, the hold change, its queued vendor request and the processed key are
        written together, or nothing is (a redelivery never ends a hold twice)."""
        with self._write() as db:
            row = db.execute("SELECT result FROM processed_keys WHERE key = ?", (key,)).fetchone()
            if row:
                return False, json.loads(row[0])
            engine, snapshot = self._load_engine(db)
            seen_before = set(engine._seen)
            stopped_before = dict(engine._stopped)
            book = self._load_book(db)
            before = dict(book.holds)
            result = apply(engine, self._load_map(db), book)
            self._save_engine(db, engine, snapshot, seen_before, stopped_before)
            self._save_book(db, book, before)
            db.execute(
                "INSERT INTO processed_keys (key, result) VALUES (?, ?)",
                (key, json.dumps(result, sort_keys=True)),
            )
            return True, result

    def load_engine(self) -> TaskEngine:
        """Read-only snapshot (e.g. for `plan_queue_sync`); changes to it are not saved."""
        with self._write() as db:
            return self._load_engine(db)[0]

    def prune_events(self, as_of: datetime) -> int:
        """Delete stored events older than the trigger window; seen keys stay."""
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("as_of must be timezone-aware")
        cutoff = as_of - timedelta(hours=self.rules.window_hours)
        with self._write() as db:
            old = [
                (source, event_id)
                for source, event_id, at in db.execute(
                    "SELECT source, event_id, at FROM lead_events"
                )
                if datetime.fromisoformat(at) < cutoff
            ]
            db.executemany("DELETE FROM lead_events WHERE source = ? AND event_id = ?", old)
        return len(old)

    # -- e-mail holds and their outbox -------------------------------------------------
    @staticmethod
    def _load_book(db: sqlite3.Connection) -> HoldBook:
        rows = db.execute(
            "SELECT vendor, campaign_id, lead_id, task_id, state, paused_at, expires_at, "
            "ended_at, end_reason FROM email_holds"
        )
        return HoldBook(
            Hold(task_id, SequenceRef(vendor, campaign, lead), datetime.fromisoformat(paused),
                 datetime.fromisoformat(expires), state, _dt(ended), reason)
            for vendor, campaign, lead, task_id, state, paused, expires, ended, reason in rows
        )  # fmt: skip

    @staticmethod
    def _save_book(db: sqlite3.Connection, book: HoldBook, before: dict) -> None:
        db.executemany(
            "INSERT INTO email_holds (vendor, campaign_id, lead_id, task_id, state, paused_at, "
            "expires_at, ended_at, end_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (vendor, campaign_id, lead_id) DO UPDATE SET "
            "task_id = excluded.task_id, state = excluded.state, paused_at = excluded.paused_at, "
            "expires_at = excluded.expires_at, ended_at = excluded.ended_at, "
            "end_reason = excluded.end_reason",
            [
                (h.ref.vendor, h.ref.campaign_id, h.ref.lead_id, h.task_id, h.state,
                 h.paused_at.isoformat(), h.expires_at.isoformat(), _iso(h.ended_at),
                 h.end_reason)
                for ref, h in book.holds.items()
                if before.get(ref) != h
            ],
        )  # fmt: skip
        ids = []
        for item in book.queued:
            cur = db.execute(
                "INSERT INTO hold_outbox (vendor, campaign_id, lead_id, task_id, kind, reason, "
                "request, created_at, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
                (item.ref.vendor, item.ref.campaign_id, item.ref.lead_id, item.task_id,
                 item.kind, item.reason, json.dumps(item.request, sort_keys=True),
                 item.created_at.isoformat()),
            )  # fmt: skip
            ids.append(cur.lastrowid)
        book.queued = [replace(item, id=i) for item, i in zip(book.queued, ids, strict=True)]

    @contextmanager
    def holds(self) -> Iterator[HoldBook]:
        """Hand out the holds; write changed holds and queued vendor requests on exit."""
        with self._write() as db:
            book = self._load_book(db)
            before = dict(book.holds)
            yield book
            self._save_book(db, book, before)

    @contextmanager
    def engine_and_holds(self) -> Iterator[tuple[TaskEngine, HoldBook]]:
        """Task change and hold change in one transaction: both written, or neither."""
        with self._write() as db:
            engine, snapshot = self._load_engine(db)
            seen_before = set(engine._seen)
            stopped_before = dict(engine._stopped)
            book = self._load_book(db)
            before = dict(book.holds)
            yield engine, book
            self._save_engine(db, engine, snapshot, seen_before, stopped_before)
            self._save_book(db, book, before)

    def load_holds(self) -> HoldBook:
        """Read-only snapshot (e.g. for `HoldPlanner.reconcile`); changes are not saved."""
        with self._write() as db:
            return self._load_book(db)

    def reconcile_holds(
        self,
        planner: HoldPlanner,
        vendor: str,
        campaign_id: str,
        paused: Iterable[SequenceRef],
        now: datetime,
        *,
        apply: bool = False,
    ) -> tuple[HoldReconcile, list[SequenceRef], list[OutboxItem]]:
        """Reconcile one campaign's holds against the vendor's complete paused set.

        Only holds of this vendor + campaign are compared (a read of one campaign says
        nothing about another). A ref that already has a `pending` request in the outbox
        (a resume not yet sent, or a pause not yet landed) is left to the relay and
        returned in `in_flight`, never queued twice or reported as missing.
        With `apply`, the remaining resumes are queued and an expired `held` hold is
        released, in one transaction; otherwise nothing is written.
        Returns (reconcile with only the resumes still to send, in_flight, queued).
        """
        paused = [r for r in paused if (r.vendor, r.campaign_id) == (vendor, campaign_id)]
        with self._write() as db:
            book = self._load_book(db)
            before = dict(book.holds)
            scoped = {
                ref: h
                for ref, h in book.holds.items()
                if (ref.vendor, ref.campaign_id) == (vendor, campaign_id)
            }
            pending = {
                SequenceRef(v, c, lead)
                for v, c, lead in db.execute(
                    "SELECT vendor, campaign_id, lead_id FROM hold_outbox "
                    "WHERE state = 'pending' AND vendor = ? AND campaign_id = ?",
                    (vendor, campaign_id),
                )
            }
            result = planner.reconcile(paused, scoped, now)
            todo = [a for a in result.resume if a.ref not in pending]
            missing = tuple(h for h in result.missing if h.ref not in pending)
            in_flight = sorted(
                ({a.ref for a in result.resume} | {h.ref for h in result.missing}) & pending,
                key=lambda r: r.lead_id,
            )
            if apply:
                for action in todo:
                    hold = scoped[action.ref]
                    if hold.state == "held":  # lease ran out and nobody expired it
                        hold = replace(
                            hold, state="released", ended_at=now, end_reason="lease_expired"
                        )
                    book.apply(hold, action, hold.task_id, now)
                self._save_book(db, book, before)
        return replace(result, resume=tuple(todo), missing=missing), in_flight, book.queued

    def expire_holds(self, planner: HoldPlanner, now: datetime) -> list[OutboxItem]:
        """Release every hold whose lease ran out and queue its resume, in one transaction."""
        with self.holds() as book:
            for hold, action in planner.expire(book.held(), now):
                book.apply(hold, action, hold.task_id, now)
        return book.queued

    @staticmethod
    def _outbox_item(row: tuple) -> OutboxItem:
        (id_, vendor, campaign, lead, task_id, kind, reason, request, created, state, attempts,
         last_error, sent_at) = row  # fmt: skip
        return OutboxItem(
            id_, task_id, kind, SequenceRef(vendor, campaign, lead), reason, json.loads(request),
            datetime.fromisoformat(created), state, attempts, last_error, _dt(sent_at),
        )  # fmt: skip

    _OUTBOX_COLS = (
        "id, vendor, campaign_id, lead_id, task_id, kind, reason, request, created_at, state, "
        "attempts, last_error, sent_at"
    )

    def hold_outbox(self, state: str | None = None) -> list[OutboxItem]:
        """Queued vendor requests in order, optionally by state (`failed` = review)."""
        sql = f"SELECT {self._OUTBOX_COLS} FROM hold_outbox"
        args: tuple = ()
        if state is not None:
            sql, args = sql + " WHERE state = ?", (state,)
        with self._write() as db:
            return [self._outbox_item(r) for r in db.execute(sql + " ORDER BY id", args)]

    def claim_hold_actions(
        self, now: datetime, limit: int = 50, *, claim: timedelta = DEFAULT_CLAIM
    ) -> list[OutboxItem]:
        """Claim requests to send now: only the **oldest** pending request per sequence ref.

        Order per lead matters (a pause sent after its own resume would leave the lead
        paused), so a later request waits until the one before it is `sent` or `failed`, and
        a ref whose head is claimed by another relay is skipped. Each claim counts an
        attempt and lasts until `now + claim`; a relay that dies leaves it to expire.
        """
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        if limit < 1 or claim <= timedelta(0):
            raise ValueError("limit and claim must be positive")
        ts, until = now.timestamp(), (now + claim).timestamp()
        with self._write() as db:
            heads: dict[tuple[str, str, str], tuple] = {}
            for row in db.execute(
                f"SELECT {self._OUTBOX_COLS}, claim_until FROM hold_outbox "
                "WHERE state = 'pending' ORDER BY id"
            ):
                heads.setdefault((row[1], row[2], row[3]), row)
            due = sorted(
                (r for r in heads.values() if r[-1] is None or r[-1] <= ts), key=lambda r: r[0]
            )[:limit]
            db.executemany(
                "UPDATE hold_outbox SET claim_until = ?, attempts = attempts + 1 WHERE id = ?",
                [(until, r[0]) for r in due],
            )
        return [replace(self._outbox_item(r[:-1]), attempts=r[10] + 1) for r in due]

    def finish_hold_action(
        self,
        item_id: int,
        result: str,
        at: datetime,
        error: str | None = None,
        *,
        max_attempts: int = DEFAULT_MAX_HOLD_ATTEMPTS,
    ) -> OutboxItem:
        """Record what the vendor said about a claimed request.

        - `sent`: 2xx -> done;
        - `retry`: timeout / 5xx / 429 — unknown whether it landed; it stays `pending` and is
          claimable again (pause / resume / stop are state-setting, so a re-send is safe)
          until `max_attempts`, then `failed`;
        - `failed`: a definitive refusal (e.g. 404 lead not in campaign) -> review.

        Raises `KeyError` for an unknown id and `ValueError` for a request that is no longer
        pending (a late answer must not reopen a finished request).
        """
        if result not in HOLD_RESULTS:
            raise ValueError(f"unknown result {result!r}; expected one of {HOLD_RESULTS}")
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("at must be timezone-aware")
        with self._write() as db:
            row = db.execute(
                "SELECT state, attempts FROM hold_outbox WHERE id = ?", (item_id,)
            ).fetchone()
            if row is None:
                raise KeyError(item_id)
            if row[0] != "pending":
                raise ValueError(f"outbox item {item_id} is already {row[0]}")
            if result == "sent":
                state, sent_at = "sent", at.isoformat()
            elif result == "retry" and row[1] < max_attempts:
                state, sent_at = "pending", None
            else:
                state, sent_at = "failed", None
            db.execute(
                "UPDATE hold_outbox SET state = ?, claim_until = NULL, last_error = ?, "
                "sent_at = ? WHERE id = ?",
                (state, error, sent_at, item_id),
            )
            out = db.execute(
                f"SELECT {self._OUTBOX_COLS} FROM hold_outbox WHERE id = ?", (item_id,)
            ).fetchone()
        return self._outbox_item(out)

    # -- phone map -------------------------------------------------------------------
    @staticmethod
    def _load_map(db: sqlite3.Connection) -> PhoneMap:
        phone_map = PhoneMap()
        for phone, lead_id, task_id, rep_id, queued_at in db.execute(
            "SELECT phone, lead_id, task_id, rep_id, queued_at FROM phone_map"
        ):
            phone_map.rows[phone] = MapRow(
                lead_id, task_id, rep_id, datetime.fromisoformat(queued_at)
            )
        return phone_map

    def load_phone_map(self) -> PhoneMap:
        """Read-only snapshot for planning and for joining a disposition back to a lead."""
        with self._write() as db:
            return self._load_map(db)

    @contextmanager
    def phone_map(self) -> Iterator[PhoneMap]:
        """Hand out the map; write changed rows on exit. Rows are never deleted."""
        with self._write() as db:
            phone_map = self._load_map(db)
            before = dict(phone_map.rows)
            yield phone_map
            db.executemany(
                "INSERT INTO phone_map (phone, lead_id, task_id, rep_id, queued_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (phone) DO UPDATE SET "
                "lead_id = excluded.lead_id, task_id = excluded.task_id, "
                "rep_id = excluded.rep_id, queued_at = excluded.queued_at",
                [
                    (phone, r.lead_id, r.task_id, r.rep_id, r.queued_at.isoformat())
                    for phone, r in sorted(phone_map.rows.items())
                    if before.get(phone) != r
                ],
            )

    # -- consent to AI-voice calls -----------------------------------------------------
    @staticmethod
    def _load_consent(db: sqlite3.Connection, lead_id: str) -> ConsentRecord | None:
        row = db.execute("SELECT doc FROM lead_consent WHERE lead_id = ?", (lead_id,)).fetchone()
        return consent_from_doc(row[0]) if row else None

    def consent_for(self, lead_id: str) -> ConsentRecord | None:
        """The lead's stored consent record (withdrawn ones included), or None."""
        with self._write() as db:
            return self._load_consent(db, lead_id)

    def put_consent(self, record: ConsentRecord) -> tuple[ConsentRecord, bool]:
        """Store `record` through `merge_consent` (raises `ConsentConflict` for an older
        record or one captured before a withdrawal); returns (stored, changed)."""
        with self._write() as db:
            current = self._load_consent(db, record.lead_id)
            merged = merge_consent(current, record)
            if merged == current:
                return merged, False
            db.execute(
                "INSERT INTO lead_consent (lead_id, doc) VALUES (?, ?) "
                "ON CONFLICT (lead_id) DO UPDATE SET doc = excluded.doc",
                (record.lead_id, consent_to_doc(merged)),
            )
            return merged, True

    def withdraw_consent(
        self, lead_id: str, at: datetime, evidence: str
    ) -> tuple[ConsentRecord, bool] | None:
        """Keep the withdrawal on the record; None when the lead has no record (nothing to
        withdraw: without one the dispatcher already holds the lead)."""
        with self._write() as db:
            current = self._load_consent(db, lead_id)
            if current is None:
                return None
            updated = withdraw(current, at, evidence)
            if updated == current:
                return current, False
            db.execute(
                "UPDATE lead_consent SET doc = ? WHERE lead_id = ?",
                (consent_to_doc(updated), lead_id),
            )
            return updated, True

    # -- AI voice attempts -------------------------------------------------------------
    @staticmethod
    def _load_attempt(db: sqlite3.Connection, key: str) -> tuple[VoiceAttempt, float | None] | None:
        row = CallStore._load_attempt_row(db, key)
        return (attempt_from_doc(row[0]), row[1]) if row else None

    @staticmethod
    def _load_attempt_row(db: sqlite3.Connection, key: str) -> tuple[str, float | None] | None:
        return db.execute(
            "SELECT doc, claim_until FROM voice_attempts WHERE idempotency_key = ?", (key,)
        ).fetchone()

    @staticmethod
    def _upsert_attempt(
        db: sqlite3.Connection, attempt: VoiceAttempt, claim_until: float | None
    ) -> None:
        db.execute(
            "INSERT INTO voice_attempts "
            "(idempotency_key, task_id, lead_id, state, sends, claim_until, doc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (idempotency_key) DO UPDATE SET "
            "state = excluded.state, sends = excluded.sends, "
            "claim_until = excluded.claim_until, doc = excluded.doc",
            (attempt.idempotency_key, attempt.task_id, attempt.lead_id, attempt.state,
             attempt.sends, claim_until, attempt_to_doc(attempt)),
        )  # fmt: skip

    def dispatch_voice(
        self,
        dispatcher: VoiceDispatcher,
        task: CallTask,
        as_of: datetime,
        context: dict[str, str] | None = None,
        *,
        claim: timedelta = DEFAULT_CLAIM,
    ) -> VoiceDecision:
        """`dispatcher.dispatch` with the attempt ledger in SQLite.

        1. The stored attempt for this task's key replaces whatever the dispatcher holds in
           memory (the database is the ledger). A live claim -> `in_flight`, nothing sent.
        2. Right before each create request the attempt is committed as `outcome_unknown`
           with `sends` counted and a claim until `as_of + claim` — compare-and-set on the
           stored row (`sends` and doc), so of two processes only one sends and a status or
           resolution written meanwhile is never overwritten; the loser gets `in_flight`.
        3. The answer (created / rejected / outcome_unknown / adopted / needs_review) is
           committed and the claim cleared. If the process dies in between, the row stays
           `outcome_unknown` and the next dispatch after the claim expires resolves it
           without a blind redial.
        """
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("as_of must be timezone-aware")
        if claim <= timedelta(0):
            raise ValueError("claim must be positive")
        key = attempt_key(task)
        now = as_of.timestamp()
        with self._write() as db:
            row = self._load_attempt_row(db, key)
        stored = (attempt_from_doc(row[0]), row[1]) if row else None
        stored_doc = row[0] if row else None
        if stored is None:
            dispatcher.attempts.pop(key, None)
            before_doc = None
        else:
            attempt, claim_until = stored
            if claim_until is not None and claim_until > now:
                return VoiceDecision("in_flight", task.task_id, "send claimed elsewhere", attempt)
            dispatcher.attempts[key] = attempt
            before_doc = attempt_to_doc(attempt)
        stored_sends = stored[0].sends if stored else 0
        until = (as_of + claim).timestamp()

        def claim_send(pending: VoiceAttempt) -> None:
            with self._write() as db:
                if stored is None:
                    cur = db.execute(
                        "INSERT OR IGNORE INTO voice_attempts "
                        "(idempotency_key, task_id, lead_id, state, sends, claim_until, doc) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (key, pending.task_id, pending.lead_id, pending.state, pending.sends,
                         until, attempt_to_doc(pending)),
                    )  # fmt: skip
                else:
                    cur = db.execute(
                        "UPDATE voice_attempts SET state = ?, sends = ?, claim_until = ?, "
                        "doc = ? WHERE idempotency_key = ? AND sends = ? AND doc = ? "
                        "AND (claim_until IS NULL OR claim_until <= ?)",
                        (pending.state, pending.sends, until, attempt_to_doc(pending), key,
                         stored_sends, stored_doc, now),
                    )  # fmt: skip
                if cur.rowcount != 1:
                    raise ClaimLost(key)

        try:
            decision = dispatcher.dispatch(task, as_of, context, before_send=claim_send)
        except ClaimLost:
            with self._write() as db:
                current = self._load_attempt(db, key)
            return VoiceDecision(
                "in_flight", task.task_id, "send claimed elsewhere", current[0] if current else None
            )
        attempt = decision.attempt
        doc = attempt_to_doc(attempt) if attempt is not None else before_doc
        if attempt is None or attempt.idempotency_key != key or doc == before_doc:
            return decision
        # compare-and-set again: after our own send the row must still carry our claim;
        # without a send (adopted / needs_review) nobody may have claimed it meanwhile
        claimed = attempt.sends != stored_sends
        with self._write() as db:
            cur = db.execute(
                "UPDATE voice_attempts SET state = ?, sends = ?, claim_until = NULL, doc = ? "
                "WHERE idempotency_key = ? AND sends = ? AND "
                + ("claim_until = ?" if claimed else "(claim_until IS NULL OR claim_until <= ?)"),
                (attempt.state, attempt.sends, doc, key, attempt.sends, until if claimed else now),
            )
        if cur.rowcount != 1:
            moved = "ledger moved on elsewhere"
            return VoiceDecision(decision.action, task.task_id, moved, attempt)
        return decision

    def record_voice_status(
        self, idempotency_key: str, provider_status: str, at: datetime, call_id: str | None = None
    ) -> VoiceAttempt:
        """Apply a provider status (webhook / poll) to the stored attempt in one transaction.
        Raises `KeyError` for a key the lab never dispatched. The claim is left as is."""
        with self._write() as db:
            stored = self._load_attempt(db, idempotency_key)
            if stored is None:
                raise KeyError(idempotency_key)
            attempt, claim_until = stored
            apply_status(attempt, provider_status, at, call_id)
            self._upsert_attempt(db, attempt, claim_until)
            return attempt

    def voice_attempts(self, state: str | None = None) -> list[VoiceAttempt]:
        """Read-only list (e.g. every `outcome_unknown` for a person to check)."""
        return [attempt for attempt, _ in self.voice_attempt_claims(state)]

    def voice_attempt_claims(
        self, state: str | None = None
    ) -> list[tuple[VoiceAttempt, datetime | None]]:
        """Like `voice_attempts`, with each row's send claim (`None` = not claimed); a claim
        later than now means a dispatch is sending right now."""
        with self._write() as db:
            if state is None:
                rows = db.execute(
                    "SELECT doc, claim_until FROM voice_attempts ORDER BY idempotency_key"
                )
            else:
                rows = db.execute(
                    "SELECT doc, claim_until FROM voice_attempts WHERE state = ? "
                    "ORDER BY idempotency_key",
                    (state,),
                )
            return [
                (attempt_from_doc(doc), None if c is None else datetime.fromtimestamp(c, UTC))
                for doc, c in rows
            ]

    def resolve_voice_attempt(
        self,
        idempotency_key: str,
        resolution: str,
        at: datetime,
        note: str,
        call_id: str | None = None,
        provider_status: str | None = None,
    ) -> VoiceAttempt:
        """A person's answer for an `outcome_unknown` attempt (`calls.voice.resolve_unknown`)
        in one transaction. Raises `KeyError` for a key the lab never dispatched and
        `ResolveConflict` while a send is claimed (a dispatch is sending right now) or when
        the attempt already has an answer. The row's doc changes, so a dispatch that read
        the row before this write loses its claim (`in_flight`) instead of overwriting it."""
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("at must be timezone-aware")
        with self._write() as db:
            stored = self._load_attempt(db, idempotency_key)
            if stored is None:
                raise KeyError(idempotency_key)
            attempt, claim_until = stored
            if claim_until is not None and claim_until > at.timestamp():
                raise ResolveConflict("a send is claimed right now; check again after it")
            resolve_unknown(attempt, resolution, at, note, call_id, provider_status)
            self._upsert_attempt(db, attempt, None)
            return attempt

    def apply_voice_webhook(
        self,
        event: VoiceCallEvent,
        provider: str,
        voice_rep: str,
        end_map: EndReasonMap | None,
        at: datetime,
        summary_map: SummaryMap | None = None,
        *,
        hold_planner: HoldPlanner | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """One `ai_voice_agent.*` webhook in one transaction: dedupe on the event key, match
        the attempt (`calls.voice_intake.match_attempt`), move it and its task, store the
        result. Returns `(False, stored result)` for a redelivery. A matched attempt whose
        send is claimed after `at` gives `(True, {"action": "deferred"})`: the event is kept
        in `deferred_voice_events` (not the key, nor any state), so the dispatch's answer is
        not overwritten and `replay_deferred_voice` — or Aircall's own redelivery — applies
        it once the dispatch has committed. Answering Aircall 200 here instead of 409 keeps
        the failure off the count that disables the webhook (R6 2026-12-22).

        With a `hold_planner`, an event that closes the task (`applied`) or stops its lead
        (`stopped`, a summary heard after a weaker close) ends the task's e-mail holds with
        that outcome in the same transaction (`calls.hold.end_task_holds`): a redelivered
        or replayed event never queues a second resume / stop. `callback`, `needs_review`,
        `late` and the rest leave the holds alone."""
        with self._write() as db:
            row = db.execute(
                "SELECT result FROM processed_keys WHERE key = ?", (event.key,)
            ).fetchone()
            if row:
                return False, json.loads(row[0])
            rows = {
                attempt.idempotency_key: (attempt, doc, claim)
                for doc, claim in db.execute("SELECT doc, claim_until FROM voice_attempts")
                for attempt in (attempt_from_doc(doc),)
            }
            attempt, why = match_attempt(event, (r[0] for r in rows.values()), provider)
            if attempt is None and self._await_call_id(db, event, rows, provider, at):
                db.execute(
                    "INSERT INTO deferred_voice_events (key, doc, deferred_at) "
                    "VALUES (?, ?, ?) ON CONFLICT (key) DO UPDATE SET tries = tries + 1",
                    (event.key, event_to_doc(event), at.isoformat()),
                )
                return True, {
                    "call_id": event.call_id,
                    "event": event.event,
                    "action": "deferred",
                    "reason": "no attempt has this call id yet (started / ended not seen)",
                }
            if attempt is None:
                result: dict[str, Any] = {"call_id": event.call_id, "event": event.event}
                result["action"] = "needs_review" if why == "ambiguous" else "unmatched"
                if why == "ambiguous":
                    result["reason"] = "several open attempts for this number"
            else:
                _, doc, claim = rows[attempt.idempotency_key]
                if claim is not None and claim > at.timestamp():
                    db.execute(
                        "INSERT INTO deferred_voice_events (key, doc, deferred_at) "
                        "VALUES (?, ?, ?) ON CONFLICT (key) DO UPDATE SET "
                        "tries = tries + 1",
                        (event.key, event_to_doc(event), at.isoformat()),
                    )
                    return True, {
                        "call_id": event.call_id,
                        "event": event.event,
                        "action": "deferred",
                        "reason": "a send for this attempt is in progress",
                        "idempotency_key": attempt.idempotency_key,
                    }
                engine, snapshot = self._load_engine(db)
                seen_before = set(engine._seen)
                stopped_before = dict(engine._stopped)
                result = apply_voice_event(event, attempt, engine, voice_rep, end_map, summary_map)
                if hold_planner is not None:
                    book = self._load_book(db)
                    before = dict(book.holds)
                    outcome = result.get("outcome")
                    if result["action"] in ("applied", "stopped") and outcome in OUTCOMES:
                        result["holds"] = end_task_holds(
                            hold_planner, book, attempt.task_id, outcome, event.at
                        )
                    self._save_book(db, book, before)
                self._save_engine(db, engine, snapshot, seen_before, stopped_before)
                if attempt_to_doc(attempt) != doc:
                    self._upsert_attempt(db, attempt, claim)
            db.execute(
                "INSERT INTO processed_keys (key, result) VALUES (?, ?)",
                (event.key, json.dumps(result, sort_keys=True)),
            )
            db.execute("DELETE FROM deferred_voice_events WHERE key = ?", (event.key,))
            return True, result

    @staticmethod
    def _await_call_id(
        db: sqlite3.Connection,
        event: VoiceCallEvent,
        rows: dict[str, tuple[VoiceAttempt, str, float | None]],
        provider: str,
        at: datetime,
    ) -> bool:
        """Park a `summary` / `escalated` event that no attempt holds the call id of yet?
        These events carry no caller number, so they can only join by call id, which
        `started` / `ended` give the attempt; Aircall does not promise the order. Parked
        only while an open attempt of this provider still waits for its call id, and for at
        most `AWAIT_CALL_ID` after it was first parked; after that it is `unmatched`."""
        if event.event not in CALL_ID_ONLY_EVENTS:
            return False
        waiting = any(
            a.provider == provider and a.call_id is None and a.state in MATCHABLE_STATES
            for a, _, _ in rows.values()
        )
        if not waiting:
            return False
        row = db.execute(
            "SELECT deferred_at FROM deferred_voice_events WHERE key = ?", (event.key,)
        ).fetchone()
        return row is None or at - datetime.fromisoformat(row[0]) < AWAIT_CALL_ID

    def deferred_voice_events(self) -> list[tuple[VoiceCallEvent, datetime, int]]:
        """Events parked by `apply_voice_webhook` during a claimed send, oldest first, with
        when they were first deferred and how often they were seen claimed."""
        with self._lock:
            rows = self._db.execute(
                "SELECT doc, deferred_at, tries FROM deferred_voice_events "
                "ORDER BY deferred_at, key"
            ).fetchall()
        return [(event_from_doc(d), datetime.fromisoformat(t), n) for d, t, n in rows]

    def replay_deferred_voice(
        self,
        provider: str,
        voice_rep: str,
        end_map: EndReasonMap | None,
        at: datetime,
        summary_map: SummaryMap | None = None,
        *,
        hold_planner: HoldPlanner | None = None,
        call_id: str | None = None,
    ) -> dict[str, Any]:
        """Apply every parked event whose send claim has ended; one transaction per event,
        so a crash midway loses nothing. An event Aircall redelivered and the route already
        processed meanwhile is dropped as `duplicate`. `call_id` limits the replay to one
        call's events (the webhook route runs it once `started` / `ended` gave an attempt
        that call id). Returns counts per result action (`deferred` = still claimed or
        still waiting for its call id, retried on the next replay) and the results."""
        results: list[dict[str, Any]] = []
        for event, _, _ in self.deferred_voice_events():
            if call_id is not None and event.call_id != call_id:
                continue
            first, result = self.apply_voice_webhook(
                event, provider, voice_rep, end_map, at, summary_map, hold_planner=hold_planner
            )
            if not first:
                with self._write() as db:
                    db.execute("DELETE FROM deferred_voice_events WHERE key = ?", (event.key,))
                result = {**result, "duplicate": True}
            results.append(result)
        counts: dict[str, int] = {}
        for r in results:
            name = "duplicate" if r.get("duplicate") else str(r.get("action"))
            counts[name] = counts.get(name, 0) + 1
        return {"counts": counts, "results": results}
