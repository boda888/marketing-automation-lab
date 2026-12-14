"""Aircall Power Dialer client: read the reps' queues, apply a `QueuePlan`, commit the map.

Endpoints (Public API v1, `https://api.aircall.io/v1`, Basic `api_id:api_token` or OAuth
Bearer), as the `aircall-api` 2.1.0 client calls them — not run against a live account,
developer.aircall.io was DNS-blocked from the build environment (research R6 2026-12-03):

- `GET    /users/{user_id}/dialer_campaign/phone_numbers` -> `{"numbers": [{id, number,
  called, created_at}]}` (the list key is `numbers`, not `phone_numbers`);
- `POST   /users/{user_id}/dialer_campaign/phone_numbers` `{"phone_numbers": [...]}`;
- `DELETE /users/{user_id}/dialer_campaign/phone_numbers/{id}`.

Rate limit: 120 requests / minute per API key, and going over blocks the key for 60 s (from
a search summary of Aircall's best-practices page, not opened). The client paces calls at
`min_interval_seconds` (0.5 s = 120 / min) and on a 429 waits `Retry-After` (delta seconds
or HTTP date) or 60 s when absent. A wait longer than `max_wait_seconds` is not slept: the
run stops and every call not yet made is reported `not_attempted` — the limit is per key,
so the next call would only be refused too, and the next schedule tick replans anyway.

Retry rules per call (same table as project 09's `reliability.retry`):

- GET and DELETE are idempotent: retried on 408 / 425 / 429 / 5xx and transport errors; a
  DELETE answered 404 means the entry is already gone and counts as removed;
- POST (add numbers) is a create: retried only on 429 or when the request surely never
  left. A 5xx or a timeout after sending is `unknown` — the numbers may be in the queue.
  No map row is committed for them; the next plan reads the queue and either adopts the
  entry (it matches the rep's open task) or adds it again. Never a blind re-send.

`sync_queues` is the whole tick for a cron job or an n8n Execute Command node:
release due callbacks -> read every rep queue -> plan -> apply -> commit map rows. A rep
whose queue could not be read is left out of the plan's adds (the planner would treat a
missing queue as empty and add duplicates) and reported in `unread`.
"""

from __future__ import annotations

import base64
import email.utils
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol
from urllib.parse import urlparse

from calls.hours import CallingHours
from calls.queue import MapRow, QueueEntry, QueuePlan, plan_queue_sync
from calls.store import CallStore

BASE_URL = "https://api.aircall.io/v1"
RETRYABLE = frozenset({408, 425, 429, 500, 502, 503, 504})
DEFAULT_429_WAIT = 60.0

Status = Literal["ok", "failed", "unknown", "not_attempted"]


@dataclass(frozen=True)
class HttpCall:
    method: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict)
    json: Any = None


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: Any = None
    headers: Mapping[str, str] = field(default_factory=dict)


class TransportError(Exception):
    """No HTTP answer. `reached_vendor` is False only when the request surely never left."""

    def __init__(self, message: str = "", *, reached_vendor: bool = True) -> None:
        super().__init__(message)
        self.reached_vendor = reached_vendor


class Transport(Protocol):
    def send(self, call: HttpCall) -> HttpResponse: ...


class RateLimited(Exception):
    """The vendor asked for a longer wait than the run may sleep."""

    def __init__(self, wait_seconds: float) -> None:
        super().__init__(f"rate limited for {wait_seconds:.0f} s")
        self.wait_seconds = wait_seconds


def basic_auth(api_id: str, api_token: str) -> str:
    return "Basic " + base64.b64encode(f"{api_id}:{api_token}".encode()).decode()


def retry_after_seconds(headers: Mapping[str, str], now: datetime) -> float | None:
    value = next((v for k, v in headers.items() if k.lower() == "retry-after"), None)
    if value is None:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - now).total_seconds())


@dataclass(frozen=True)
class CallResult:
    status: Status
    http_status: int | None = None
    body: Any = None
    detail: str = ""


@dataclass
class AircallQueueClient:
    transport: Transport
    authorization: str  # "Basic ..." (basic_auth) or "Bearer <oauth token>"
    base_url: str = BASE_URL
    max_attempts: int = 4
    base_backoff_seconds: float = 1.0
    max_wait_seconds: float = 90.0
    min_interval_seconds: float = 0.5
    max_pages: int = 50
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    _last_call: float | None = field(default=None, init=False, repr=False)

    def _pace(self) -> None:
        if self._last_call is not None:
            gap = self.min_interval_seconds - (self.clock() - self._last_call)
            if gap > 0:
                self.sleep(gap)
        self._last_call = self.clock()

    def _wait(self, seconds: float) -> None:
        if seconds > self.max_wait_seconds:
            raise RateLimited(seconds)
        self.sleep(seconds)

    def request(self, method: str, url: str, body: Any = None) -> CallResult:
        """One call with the retry table above. Raises `RateLimited` for a long wait."""
        idempotent = method in {"GET", "DELETE"}
        headers = {"Authorization": self.authorization}
        for attempt in range(1, self.max_attempts + 1):
            last = attempt == self.max_attempts
            backoff = self.base_backoff_seconds * 2 ** (attempt - 1)
            self._pace()
            try:
                resp = self.transport.send(HttpCall(method, url, headers, body))
            except TransportError as exc:
                if idempotent or not exc.reached_vendor:
                    if last:
                        return CallResult("failed", detail=f"transport: {exc}")
                    self._wait(backoff)
                    continue
                return CallResult("unknown", detail=f"transport after send: {exc}")
            if 200 <= resp.status < 300:
                return CallResult("ok", resp.status, resp.body)
            if resp.status == 404 and method == "DELETE":
                return CallResult("ok", 404, detail="already gone")
            if resp.status == 429:
                wait = retry_after_seconds(resp.headers, self.now())
                if last:
                    return CallResult("failed", 429, detail="rate limited, attempts used up")
                self._wait(DEFAULT_429_WAIT if wait is None else wait)
                continue
            if resp.status in RETRYABLE:
                if not idempotent:
                    return CallResult("unknown", resp.status, resp.body, "server error after send")
                if last:
                    return CallResult("failed", resp.status, resp.body, "attempts used up")
                self._wait(backoff)
                continue
            return CallResult("failed", resp.status, resp.body, "rejected")
        raise AssertionError("unreachable")  # pragma: no cover

    def _queue_url(self, user_id: int) -> str:
        return f"{self.base_url}/users/{user_id}/dialer_campaign/phone_numbers"

    def read_queue(self, user_id: int) -> tuple[list[QueueEntry] | None, str]:
        """Every entry of one user's Power Dialer queue, or (None, reason).

        Follows `meta.next_page_link` if the response carries one (the 2.1.0 client reads a
        single page; whether this list is paginated is unconfirmed), only on the same host.
        """
        url: str | None = self._queue_url(user_id)
        host = urlparse(self.base_url).netloc
        entries: list[QueueEntry] = []
        for _ in range(self.max_pages):
            res = self.request("GET", url)
            if res.status != "ok":
                return None, f"{res.http_status or ''} {res.detail}".strip()
            body = res.body if isinstance(res.body, dict) else {}
            items = body.get("numbers")
            if not isinstance(items, list):
                return None, "response has no 'numbers' list"
            try:
                for item in items:
                    created = datetime.fromisoformat(str(item["created_at"]).replace("Z", "+00:00"))
                    if created.tzinfo is None:
                        raise ValueError("naive created_at")
                    entries.append(
                        QueueEntry(
                            int(item["id"]), str(item["number"]), bool(item["called"]), created
                        )
                    )
            except (KeyError, TypeError, ValueError) as exc:
                return None, f"malformed entry: {exc!r}"
            nxt = (body.get("meta") or {}).get("next_page_link")
            if not nxt:
                return entries, ""
            if urlparse(nxt).netloc != host:
                return None, "next_page_link on another host"
            url = nxt
        return None, f"more than {self.max_pages} pages"

    def add_numbers(self, user_id: int, numbers: list[str]) -> CallResult:
        return self.request("POST", self._queue_url(user_id), {"phone_numbers": numbers})

    def delete_entry(self, user_id: int, entry_id: int) -> CallResult:
        return self.request("DELETE", f"{self._queue_url(user_id)}/{entry_id}")


@dataclass
class ApplyReport:
    added: dict[str, list[str]] = field(default_factory=dict)
    add_failed: dict[str, list[tuple[str, Status, str]]] = field(default_factory=dict)
    removed: list[tuple[str, int, str]] = field(default_factory=list)
    remove_failed: list[tuple[str, int, Status, str]] = field(default_factory=list)
    commit_rows: dict[str, MapRow] = field(default_factory=dict)
    rate_limited_for: float | None = None


def apply_plan(
    client: AircallQueueClient,
    plan: QueuePlan,
    user_ids: Mapping[str, int],
    *,
    chunk_size: int = 50,
) -> ApplyReport:
    """Make the plan's dialer calls: removals first (a reassigned number leaves the old
    queue before it enters the new one), then adds in chunks. `commit_rows` holds the map
    rows that may be written: adopted entries (no call needed) and numbers whose add chunk
    succeeded — never a number whose add failed, was unknown or was not attempted."""
    if chunk_size < 1:
        raise ValueError("chunk_size must be >= 1")
    report = ApplyReport()
    adding = {p for phones in plan.add.values() for p in phones}
    report.commit_rows = {p: r for p, r in plan.map_upserts.items() if p not in adding}
    pending_removes = list(plan.remove)
    pending_adds = [
        (rep, phones[i : i + chunk_size])
        for rep, phones in sorted(plan.add.items())
        for i in range(0, len(phones), chunk_size)
    ]

    def skip_rest(reason: str) -> None:
        for r in pending_removes:
            report.remove_failed.append((r.rep_id, r.entry_id, "not_attempted", reason))
        for rep, chunk in pending_adds:
            report.add_failed.setdefault(rep, []).extend(
                (p, "not_attempted", reason) for p in chunk
            )
        pending_removes.clear()
        pending_adds.clear()

    try:
        while pending_removes:
            r = pending_removes[0]
            user = user_ids.get(r.rep_id)
            if user is None:
                res = CallResult("failed", detail="no Aircall user id for rep")
            else:
                res = client.delete_entry(user, r.entry_id)
            pending_removes.pop(0)
            if res.status == "ok":
                report.removed.append((r.rep_id, r.entry_id, r.reason))
            else:
                report.remove_failed.append((r.rep_id, r.entry_id, res.status, res.detail))
        while pending_adds:
            rep, chunk = pending_adds[0]
            user = user_ids.get(rep)
            if user is None:
                res = CallResult("failed", detail="no Aircall user id for rep")
            else:
                res = client.add_numbers(user, chunk)
            pending_adds.pop(0)
            if res.status == "ok":
                report.added.setdefault(rep, []).extend(chunk)
                for p in chunk:
                    report.commit_rows[p] = plan.map_upserts[p]
            else:
                detail = f"{res.http_status or ''} {res.detail}".strip()
                report.add_failed.setdefault(rep, []).extend((p, res.status, detail) for p in chunk)
    except RateLimited as exc:
        report.rate_limited_for = exc.wait_seconds
        skip_rest(f"rate limited for {exc.wait_seconds:.0f} s")
    return report


@dataclass
class SyncReport:
    released: list[str]
    unread: dict[str, str]
    plan: QueuePlan
    applied: ApplyReport
    written: list[str]
    rejected: dict[str, str]


def _without_reps(plan: QueuePlan, reps: Iterable[str]) -> QueuePlan:
    reps = set(reps)
    dropped = {p for rep in reps for p in plan.add.get(rep, [])}
    return QueuePlan(
        add={r: v for r, v in plan.add.items() if r not in reps},
        remove=[r for r in plan.remove if r.rep_id not in reps],
        map_upserts={p: row for p, row in plan.map_upserts.items() if p not in dropped},
        conflicts=plan.conflicts,
        awaiting_outcome=plan.awaiting_outcome,
        foreign=plan.foreign,
        held=plan.held,
    )


def sync_queues(
    store: CallStore,
    client: AircallQueueClient,
    user_ids: Mapping[str, int],
    as_of: datetime,
    *,
    chunk_size: int = 50,
    hours: CallingHours | None = None,
    voice_reps: Collection[str] = (),
) -> SyncReport:
    """One schedule tick: release due callbacks, read queues, plan, apply, commit.

    `user_ids` maps every rep id the lab uses to the rep's Aircall user id. Open tasks of a
    rep without one, or whose queue read failed, are not added anywhere this tick.
    `voice_reps` own tasks an AI voice agent rings (`calls.voice_batch`): they have no
    dialer queue by design, so they are neither read nor reported as unread, and their
    tasks are never added to a queue (a human entry of a task moved to them is removed)."""
    if set(voice_reps) & set(user_ids):
        raise ValueError("a voice rep cannot also have a dialer queue")
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be timezone-aware")
    with store.engine() as engine:
        released = [t.task_id for t in engine.release_due(as_of)]
        tasks = list(engine.tasks.values())
    reps = {t.rep_id for t in tasks if t.is_open} | set(user_ids)
    phone_map = store.load_phone_map()
    reps |= {row.rep_id for row in phone_map.rows.values()}
    queues: dict[str, list[QueueEntry]] = {}
    unread: dict[str, str] = {}
    try:
        for rep in sorted(reps - set(voice_reps)):
            user = user_ids.get(rep)
            if user is None:
                unread[rep] = "no Aircall user id for rep"
                continue
            entries, reason = client.read_queue(user)
            if entries is None:
                unread[rep] = reason
            else:
                queues[rep] = entries
    except RateLimited as exc:
        for rep in sorted(reps - set(voice_reps)):
            if rep not in queues:
                unread.setdefault(rep, f"rate limited for {exc.wait_seconds:.0f} s")
    plan = plan_queue_sync(tasks, queues, phone_map, as_of, hours)
    plan = _without_reps(plan, set(unread) | set(voice_reps))
    applied = apply_plan(client, plan, user_ids, chunk_size=chunk_size)
    written, rejected = commit_rows(store, applied.commit_rows)
    return SyncReport(released, unread, plan, applied, written, rejected)


def commit_rows(store: CallStore, rows: Mapping[str, MapRow]) -> tuple[list[str], dict[str, str]]:
    """Write map rows that still match their task's lead and phone (same check as the
    API's `/v1/calls/queue/commit`)."""
    tasks = store.load_engine().tasks
    written: list[str] = []
    rejected: dict[str, str] = {}
    with store.phone_map() as pm:
        for phone, row in sorted(rows.items()):
            task = tasks.get(row.task_id)
            if task is None:
                rejected[phone] = "unknown task"
            elif task.lead_id != row.lead_id or task.phone != phone:
                rejected[phone] = "row does not match the task's lead and phone"
            else:
                pm.rows[phone] = row
                written.append(phone)
    return written, rejected


__all__ = [
    "AircallQueueClient",
    "ApplyReport",
    "HttpCall",
    "HttpResponse",
    "RateLimited",
    "SyncReport",
    "TransportError",
    "apply_plan",
    "basic_auth",
    "commit_rows",
    "retry_after_seconds",
    "sync_queues",
]
