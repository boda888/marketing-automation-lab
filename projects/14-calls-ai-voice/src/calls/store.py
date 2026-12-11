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

The whole state is loaded per transaction. That is fine for thousands of leads; beyond that
the engine needs per-lead loading, which it does not have yet.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from calls.queue import MapRow, PhoneMap
from calls.tasks import CallTask, EngagementEvent, TaskEngine, TriggerRules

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
CREATE TABLE IF NOT EXISTS processed_keys (
    key    TEXT PRIMARY KEY,
    result TEXT NOT NULL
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
