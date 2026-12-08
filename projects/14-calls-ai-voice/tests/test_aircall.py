from datetime import UTC, datetime, timedelta

import pytest
from calls import CallStore, EngagementEvent, Lead
from calls.aircall import (
    AircallQueueClient,
    HttpResponse,
    TransportError,
    apply_plan,
    basic_auth,
    retry_after_seconds,
    sync_queues,
)
from calls.queue import QueuePlan, Removal

T0 = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
P1, P2, P3 = "+442079460001", "+442079460002", "+442079460003"
USERS = {"rep-a": 101, "rep-b": 102}
BASE = "https://api.aircall.io/v1"


class FakeAircall:
    """In-memory Power Dialer queues behind the three endpoints; scripted failures."""

    def __init__(self, queues=None):
        self.queues = {u: list(v) for u, v in (queues or {}).items()}
        self.next_id = 1000
        self.calls = []
        self.script = []  # (method, path-suffix, response | exception), consumed in order

    def put(self, user, number, called=False):
        self.next_id += 1
        self.queues.setdefault(user, []).append(
            {"id": self.next_id, "number": number, "called": called, "created_at": T0.isoformat()}
        )
        return self.next_id

    def send(self, call):
        self.calls.append((call.method, call.url, call.json))
        assert call.headers["Authorization"].startswith("Basic ")
        for i, (method, suffix, outcome) in enumerate(self.script):
            if method == call.method and call.url.endswith(suffix):
                del self.script[i]
                if isinstance(outcome, Exception):
                    raise outcome
                if outcome.status >= 300 or call.method == "GET":
                    return outcome
                break  # a scripted 2xx on a write still applies the write below
        path = call.url.removeprefix(BASE)
        parts = path.strip("/").split("/")
        user = int(parts[1])
        if call.method == "GET":
            return HttpResponse(200, {"numbers": list(self.queues.get(user, []))})
        if call.method == "POST":
            for n in call.json["phone_numbers"]:
                self.put(user, n)
            return HttpResponse(201, None)
        if call.method == "DELETE":
            entry = int(parts[-1])
            before = len(self.queues.get(user, []))
            self.queues[user] = [e for e in self.queues.get(user, []) if e["id"] != entry]
            return HttpResponse(204 if len(self.queues[user]) < before else 404)
        raise AssertionError(call)

    def numbers(self, user):
        return [e["number"] for e in self.queues.get(user, [])]


def client(fake, **kw):
    sleeps = []
    c = AircallQueueClient(
        fake, basic_auth("id", "tok"), sleep=sleeps.append, clock=lambda: 0.0, now=lambda: T0, **kw
    )
    c.min_interval_seconds = 0.0
    return c, sleeps


def store_with(*leads):
    store = CallStore(":memory:")
    with store.engine() as eng:
        for i, lead in enumerate(leads):
            e = EngagementEvent(
                "instantly", f"r{i}", lead.lead_id, "reply", T0, reply_class="interested"
            )
            eng.ingest(e, lead)
    return store


def test_sync_adds_open_tasks_and_commits_the_map():
    fake = FakeAircall()
    store = store_with(Lead("l1", P1, "rep-a"), Lead("l2", P2, "rep-b"))
    c, _ = client(fake)
    rep = sync_queues(store, c, USERS, T0)
    assert fake.numbers(101) == [P1] and fake.numbers(102) == [P2]
    assert sorted(rep.written) == [P1, P2] and rep.unread == {}
    assert store.load_phone_map().lookup_number("+44 20 7946 0001").lead_id == "l1"
    # second tick against the now-filled queues makes no write call
    fake.calls.clear()
    rep = sync_queues(store, c, USERS, T0 + timedelta(minutes=5))
    assert [m for m, _, _ in fake.calls] == ["GET", "GET"]
    assert rep.plan.is_empty


def test_closed_task_is_deleted_and_foreign_entries_stay():
    fake = FakeAircall()
    store = store_with(Lead("l1", P1, "rep-a"))
    c, _ = client(fake)
    sync_queues(store, c, USERS, T0)
    fake.put(101, "+44 20 7946 0099")  # added by the rep by hand
    with store.engine() as eng:
        meeting = EngagementEvent("hubspot", "m1", "l1", "meeting_booked", T0 + timedelta(hours=1))
        eng.ingest(meeting, Lead("l1", P1, "rep-a"))
    rep = sync_queues(store, c, USERS, T0 + timedelta(hours=1))
    assert fake.numbers(101) == ["+44 20 7946 0099"]
    assert [r[2] for r in rep.applied.removed] == ["task_closed"]
    assert [f[2] for f in rep.plan.foreign] == ["+44 20 7946 0099"]


def test_failed_add_commits_no_map_row_and_is_planned_again():
    fake = FakeAircall()
    store = store_with(Lead("l1", P1, "rep-a"))
    fake.script.append(("POST", "/users/101/dialer_campaign/phone_numbers", HttpResponse(422, {})))
    c, _ = client(fake)
    rep = sync_queues(store, c, USERS, T0)
    assert rep.written == [] and fake.numbers(101) == []
    assert rep.applied.add_failed["rep-a"] == [(P1, "failed", "422 rejected")]
    assert store.load_phone_map().get(P1) is None
    rep = sync_queues(store, c, USERS, T0 + timedelta(minutes=5))
    assert rep.written == [P1] and fake.numbers(101) == [P1]


def test_add_5xx_is_unknown_never_resent_then_adopted_from_the_queue():
    fake = FakeAircall()
    store = store_with(Lead("l1", P1, "rep-a"))
    # the add landed at Aircall but the answer was a 502
    fake.script.append(("POST", "/phone_numbers", HttpResponse(502)))
    real_send = fake.send

    def landed_then_502(call):
        if call.method == "POST" and fake.script:
            fake.put(101, call.json["phone_numbers"][0])
        return real_send(call)

    fake.send = landed_then_502
    c, sleeps = client(fake)
    rep = sync_queues(store, c, USERS, T0)
    assert rep.applied.add_failed["rep-a"][0][1] == "unknown"
    assert [m for m, _, _ in fake.calls].count("POST") == 1 and sleeps == []
    assert store.load_phone_map().get(P1) is None
    rep = sync_queues(store, c, USERS, T0 + timedelta(minutes=5))
    assert fake.numbers(101) == [P1]  # adopted, not added twice
    assert rep.written == [P1] and rep.plan.add == {}


def test_post_transport_error_before_send_is_retried_after_send_is_unknown():
    fake = FakeAircall()
    c, sleeps = client(fake)
    fake.script.append(("POST", "/phone_numbers", TransportError("dns", reached_vendor=False)))
    assert c.add_numbers(101, [P1]).status == "ok"
    assert sleeps == [1.0] and fake.numbers(101) == [P1]
    fake.script.append(("POST", "/phone_numbers", TransportError("read timeout")))
    assert c.add_numbers(101, [P2]).status == "unknown"


def test_get_retries_5xx_and_429_honours_retry_after():
    fake = FakeAircall()
    fake.put(101, P1)
    fake.script += [
        ("GET", "/phone_numbers", HttpResponse(503)),
        ("GET", "/phone_numbers", HttpResponse(429, None, {"Retry-After": "7"})),
        ("GET", "/phone_numbers", HttpResponse(429)),
    ]
    c, sleeps = client(fake)
    entries, reason = c.read_queue(101)
    assert reason == "" and [e.number for e in entries] == [P1]
    assert sleeps == [1.0, 7.0, 60.0]  # backoff, Retry-After, Aircall's 60 s block


def test_long_rate_limit_stops_the_run_and_reports_the_rest_not_attempted():
    fake = FakeAircall()
    plan = QueuePlan(
        add={"rep-a": [P1], "rep-b": [P2]},
        remove=[Removal("rep-a", 5, P3, "task_closed")],
    )
    fake.script.append(
        ("DELETE", "/phone_numbers/5", HttpResponse(429, None, {"Retry-After": "600"}))
    )
    c, sleeps = client(fake)
    rep = apply_plan(c, plan, USERS)
    assert rep.rate_limited_for == 600 and sleeps == []
    assert rep.remove_failed[0][2] == "not_attempted"
    assert {p for v in rep.add_failed.values() for p, *_ in v} == {P1, P2}
    assert [m for m, _, _ in fake.calls] == ["DELETE"]


def test_delete_404_counts_as_removed():
    c, _ = client(FakeAircall())
    rep = apply_plan(c, QueuePlan(remove=[Removal("rep-a", 77, P1, "task_closed")]), USERS)
    assert rep.removed == [("rep-a", 77, "task_closed")] and rep.remove_failed == []


def test_unreadable_queue_gets_no_adds():
    fake = FakeAircall()
    store = store_with(Lead("l1", P1, "rep-a"), Lead("l2", P2, "rep-b"))
    fake.script += [("GET", "/users/101/dialer_campaign/phone_numbers", HttpResponse(404))]
    c, _ = client(fake)
    rep = sync_queues(store, c, USERS, T0)
    assert rep.unread == {"rep-a": "404 rejected"}
    assert fake.numbers(101) == [] and fake.numbers(102) == [P2]
    assert rep.written == [P2]


def test_rep_without_aircall_user_is_reported_not_added():
    fake = FakeAircall()
    store = store_with(Lead("l1", P1, "rep-z"))
    c, _ = client(fake)
    rep = sync_queues(store, c, USERS, T0)
    assert rep.unread["rep-z"] == "no Aircall user id for rep"
    assert [m for m, _, _ in fake.calls] == ["GET", "GET"]


def test_adds_are_chunked_and_only_the_failed_chunk_is_uncommitted():
    fake = FakeAircall()
    store = store_with(*(Lead(f"l{i}", f"+44207946000{i}", "rep-a") for i in range(1, 4)))
    fake.script.append(("POST", "/phone_numbers", HttpResponse(201)))  # first chunk ok
    fake.script.append(("POST", "/phone_numbers", HttpResponse(400)))  # second rejected
    c, _ = client(fake)
    rep = sync_queues(store, c, USERS, T0, chunk_size=2)
    assert rep.written == [P1, P2]
    assert rep.applied.add_failed["rep-a"] == [(P3, "failed", "400 rejected")]


def test_pagination_follows_next_page_link_on_same_host_only():
    pages = {
        f"{BASE}/users/101/dialer_campaign/phone_numbers": {
            "numbers": [
                {"id": 1, "number": P1, "called": False, "created_at": "2026-12-08T09:00:00Z"}
            ],
            "meta": {"next_page_link": f"{BASE}/users/101/dialer_campaign/phone_numbers?page=2"},
        },
        f"{BASE}/users/101/dialer_campaign/phone_numbers?page=2": {
            "numbers": [
                {"id": 2, "number": P2, "called": True, "created_at": "2026-12-08T09:01:00Z"}
            ],
            "meta": {"next_page_link": None},
        },
    }

    class Pager:
        def send(self, call):
            return HttpResponse(200, pages[call.url])

    c, _ = client(Pager())
    entries, _ = c.read_queue(101)
    assert [(e.entry_id, e.called) for e in entries] == [(1, False), (2, True)]
    pages[f"{BASE}/users/101/dialer_campaign/phone_numbers?page=2"]["meta"] = {
        "next_page_link": "https://evil.example/steal"
    }
    pages[f"{BASE}/users/101/dialer_campaign/phone_numbers"]["meta"]["next_page_link"] = (
        "https://evil.example/steal"
    )
    assert c.read_queue(101) == (None, "next_page_link on another host")


def test_malformed_queue_response_is_unread_not_empty():
    class Bad:
        def send(self, call):
            return HttpResponse(200, {"phone_numbers": []})

    c, _ = client(Bad())
    assert c.read_queue(101) == (None, "response has no 'numbers' list")


def test_retry_after_http_date_and_pacing():
    assert retry_after_seconds({"retry-after": "Tue, 08 Dec 2026 09:00:30 GMT"}, T0) == 30
    assert retry_after_seconds({"Retry-After": "soon"}, T0) is None
    now = [0.0]
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        now[0] += s

    c = AircallQueueClient(FakeAircall(), basic_auth("i", "t"), sleep=sleep, clock=lambda: now[0])
    c.read_queue(101)
    now[0] += 0.1  # 0.1 s of work between the two calls
    c.read_queue(101)
    c.read_queue(101)  # immediately again: a full interval
    assert sleeps == [pytest.approx(0.4), pytest.approx(0.5)]  # 120 / min pacing


def test_naive_as_of_is_rejected():
    with pytest.raises(ValueError):
        sync_queues(CallStore(":memory:"), client(FakeAircall())[0], USERS, datetime(2026, 12, 8))
