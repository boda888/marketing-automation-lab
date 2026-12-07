from datetime import UTC, datetime, timedelta

import pytest
from calls import CallStore
from calls.api import app_from_env, create_app
from fastapi.testclient import TestClient

T0 = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
P1 = "+442079460001"
TOKEN = "s3cret-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def item(eid, kind="reply", lead="lead-1", at=T0, phone="+44 20 7946 0001", **kw):
    event = {"source": "instantly", "event_id": eid, "lead_id": lead, "kind": kind}
    event["at"] = at.isoformat() if isinstance(at, datetime) else at
    if kind == "reply":
        event.setdefault("reply_class", kw.pop("reply_class", "interested"))
    event.update(kw)
    return {"event": event, "lead": {"lead_id": lead, "phone": phone, "owner_rep": "rep-a"}}


@pytest.fixture
def store(tmp_path):
    with CallStore(tmp_path / "calls.db") as s:
        yield s


@pytest.fixture
def client(store):
    return TestClient(create_app(store, api_token=TOKEN))


def post_events(client, *items):
    r = client.post("/v1/calls/events", json={"items": list(items)}, headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


def open_task(client):
    return post_events(client, item("r1"))["decisions"][0]["task"]["task_id"]


def test_token_required(client):
    assert client.post("/v1/calls/events", json={"items": []}).status_code == 401
    bad = {"Authorization": "Bearer nope"}
    assert client.get("/v1/calls/tasks", headers=bad).status_code == 401
    assert client.get("/healthz").json()["ok"] is True


def test_app_from_env_refuses_without_token(monkeypatch, tmp_path):
    monkeypatch.delenv("CALLS_API_TOKEN", raising=False)
    with pytest.raises(RuntimeError):
        app_from_env()
    monkeypatch.setenv("CALLS_API_TOKEN", TOKEN)
    monkeypatch.setenv("CALLS_DB_PATH", str(tmp_path / "env.db"))
    assert TestClient(app_from_env()).get("/healthz").status_code == 200


def test_batch_decides_per_item_and_rejects_bad_items_without_failing_the_rest(client):
    body = post_events(
        client,
        item("r1"),
        item("r1"),  # redelivery inside the same batch
        item("n1", at="2026-12-07T09:00:00"),  # naive time
        item("x1", kind="purchase"),
        item("o1", kind="open", lead="lead-2"),
    )
    actions = [d["action"] for d in body["decisions"]]
    assert actions == ["created", "duplicate_event", "not_triggered"]
    assert [r["index"] for r in body["rejected"]] == [2, 3]
    assert "timezone" in body["rejected"][0]["reason"]
    assert body["counts"] == {"created": 1, "duplicate_event": 1, "not_triggered": 1}
    task = body["decisions"][0]["task"]
    assert task["phone"] == P1 and task["state"] == "call"
    assert task["evidence"] == [["instantly", "r1", "reply"]]


def test_lead_id_mismatch_is_rejected(client):
    bad = item("r1")
    bad["lead"]["lead_id"] = "someone-else"
    body = post_events(client, bad)
    assert body["decisions"] == [] and body["rejected"][0]["reason"].startswith("event and lead")


def test_decisions_persist_and_redelivery_in_a_later_request_is_a_duplicate(client, store):
    open_task(client)
    again = post_events(client, item("r1"))
    assert again["decisions"][0]["action"] == "duplicate_event"
    assert len(store.load_engine().tasks) == 1


def test_list_and_get_tasks(client):
    task_id = open_task(client)
    post_events(client, item("r2", lead="lead-2", phone="+44 20 7946 0002"))
    listed = client.get("/v1/calls/tasks", params={"lead_id": "lead-1"}, headers=AUTH).json()
    assert listed["count"] == 1 and listed["tasks"][0]["task_id"] == task_id
    assert client.get("/v1/calls/tasks", params={"state": "done"}, headers=AUTH).json() == {
        "tasks": [],
        "count": 0,
    }
    assert client.get(f"/v1/calls/tasks/{task_id}", headers=AUTH).json()["lead_id"] == "lead-1"
    assert client.get("/v1/calls/tasks/ct_missing", headers=AUTH).status_code == 404


def test_outcome_returns_the_sequence_hint_and_stops_the_lead(client, store):
    task_id = open_task(client)
    at = (T0 + timedelta(hours=2)).isoformat()
    r = client.post(
        f"/v1/calls/tasks/{task_id}/outcome", json={"outcome": "meeting", "at": at}, headers=AUTH
    )
    assert r.status_code == 200
    assert r.json()["sequence_hint"] == "stop"
    assert r.json()["task"]["state"] == "done"
    later = post_events(client, item("r9", at=T0 + timedelta(days=40)))
    assert later["decisions"][0]["action"] == "skipped"


def test_outcome_errors_map_to_status_codes_and_change_nothing(client, store):
    task_id = open_task(client)
    at = (T0 + timedelta(hours=1)).isoformat()
    url = f"/v1/calls/tasks/{task_id}/outcome"
    assert client.post(url, json={"outcome": "great", "at": at}, headers=AUTH).status_code == 422
    naive = {"outcome": "connected", "at": "2026-12-07T10:00:00"}
    assert client.post(url, json=naive, headers=AUTH).status_code == 422
    missing = "/v1/calls/tasks/ct_missing/outcome"
    assert (
        client.post(missing, json={"outcome": "connected", "at": at}, headers=AUTH).status_code
        == 404
    )
    assert store.load_engine().tasks[task_id].state == "call"
    # the lead unsubscribes while the rep is dialling: the outcome now conflicts
    post_events(client, item("u1", kind="unsubscribe", at=T0 + timedelta(minutes=30)))
    r = client.post(url, json={"outcome": "connected", "at": at}, headers=AUTH)
    assert r.status_code == 409
    assert store.load_engine().tasks[task_id].state == "cancelled"


def test_callback_then_plan_releases_it_when_due(client):
    task_id = open_task(client)
    body = {
        "at": (T0 + timedelta(hours=1)).isoformat(),
        "callback_at": (T0 + timedelta(days=1)).isoformat(),
    }
    r = client.post(f"/v1/calls/tasks/{task_id}/callback", json=body, headers=AUTH)
    assert r.status_code == 200 and r.json()["task"]["state"] == "callback"
    past = {"at": body["at"], "callback_at": T0.isoformat()}
    bad = client.post(f"/v1/calls/tasks/{task_id}/callback", json=past, headers=AUTH)
    assert bad.status_code == 422

    early = {"as_of": (T0 + timedelta(hours=2)).isoformat(), "queues": {"rep-a": []}}
    plan = client.post("/v1/calls/queue/plan", json=early, headers=AUTH).json()
    assert plan["released"] == [] and plan["plan"]["add"] == {}

    due = {"as_of": (T0 + timedelta(days=1, hours=1)).isoformat(), "queues": {"rep-a": []}}
    plan = client.post("/v1/calls/queue/plan", json=due, headers=AUTH).json()
    assert plan["released"] == [task_id]
    assert plan["plan"]["add"] == {"rep-a": [P1]}


def test_plan_commit_and_next_plan_is_empty(client, store):
    task_id = open_task(client)
    req = {"as_of": T0.isoformat(), "queues": {"rep-a": []}}
    plan = client.post("/v1/calls/queue/plan", json=req, headers=AUTH).json()["plan"]
    assert plan["add"] == {"rep-a": [P1]}
    rows = plan["map_upserts"]
    assert rows == [
        {
            "phone": P1,
            "lead_id": "lead-1",
            "task_id": task_id,
            "rep_id": "rep-a",
            "queued_at": T0.isoformat(),
        }
    ]
    assert store.load_phone_map().get(P1) is None  # planning writes nothing to the map

    r = client.post("/v1/calls/queue/commit", json={"rows": rows}, headers=AUTH).json()
    assert r == {"written": [P1], "rejected": []}
    assert store.load_phone_map().lookup_number("+44 20 7946 0001").task_id == task_id

    entry = {"id": 11, "number": "+44 20 7946 0001", "called": False, "created_at": T0.isoformat()}
    again = {"as_of": T0.isoformat(), "queues": {"rep-a": [entry]}}
    plan = client.post("/v1/calls/queue/plan", json=again, headers=AUTH).json()["plan"]
    assert plan["is_empty"] is True


def test_plan_removes_entry_of_a_closed_task_and_reports_foreign_ones(client):
    task_id = open_task(client)
    req = {"as_of": T0.isoformat(), "queues": {"rep-a": []}}
    rows = client.post("/v1/calls/queue/plan", json=req, headers=AUTH).json()["plan"]["map_upserts"]
    client.post("/v1/calls/queue/commit", json={"rows": rows}, headers=AUTH)
    at = (T0 + timedelta(hours=1)).isoformat()
    client.post(
        f"/v1/calls/tasks/{task_id}/outcome", json={"outcome": "no_answer", "at": at}, headers=AUTH
    )
    queues = {
        "rep-a": [
            {"id": 11, "number": P1, "called": True, "created_at": T0.isoformat()},
            {"id": 12, "number": "+1 555 0100 999", "called": False, "created_at": T0.isoformat()},
        ]
    }
    plan = client.post(
        "/v1/calls/queue/plan", json={"as_of": at, "queues": queues}, headers=AUTH
    ).json()["plan"]
    assert plan["remove"] == [
        {"rep_id": "rep-a", "entry_id": 11, "phone": P1, "reason": "task_closed"}
    ]
    assert plan["foreign"] == [{"rep_id": "rep-a", "entry_id": 12, "number": "+1 555 0100 999"}]


def test_plan_rejects_naive_times(client):
    naive = {"as_of": "2026-12-07T09:00:00", "queues": {}}
    assert client.post("/v1/calls/queue/plan", json=naive, headers=AUTH).status_code == 422
    entry = {"id": 1, "number": P1, "created_at": "2026-12-07T09:00:00"}
    req = {"as_of": T0.isoformat(), "queues": {"rep-a": [entry]}}
    assert client.post("/v1/calls/queue/plan", json=req, headers=AUTH).status_code == 422


def test_commit_rejects_rows_that_do_not_match_their_task(client, store):
    task_id = open_task(client)
    good = {"phone": P1, "lead_id": "lead-1", "task_id": task_id, "rep_id": "rep-a"}
    good["queued_at"] = T0.isoformat()
    rows = [
        {**good, "phone": "+442079469999"},
        {**good, "task_id": "ct_missing"},
        {**good, "queued_at": "2026-12-07T09:00:00"},
        good,
    ]
    r = client.post("/v1/calls/queue/commit", json={"rows": rows}, headers=AUTH).json()
    assert r["written"] == [P1]
    assert [x["reason"] for x in r["rejected"]] == [
        "row does not match the task's lead and phone",
        "unknown task",
        "queued_at must carry a timezone offset",
    ]
    assert set(store.load_phone_map().rows) == {P1}


def test_reassign_moves_the_number_to_the_new_rep(client):
    task_id = open_task(client)
    req = {"as_of": T0.isoformat(), "queues": {"rep-a": []}}
    rows = client.post("/v1/calls/queue/plan", json=req, headers=AUTH).json()["plan"]["map_upserts"]
    client.post("/v1/calls/queue/commit", json={"rows": rows}, headers=AUTH)
    at = (T0 + timedelta(hours=1)).isoformat()
    url = f"/v1/calls/tasks/{task_id}/reassign"
    r = client.post(url, json={"rep_id": "rep-b", "at": at}, headers=AUTH)
    assert r.status_code == 200 and r.json()["task"]["rep_id"] == "rep-b"
    entry = {"id": 11, "number": P1, "called": False, "created_at": T0.isoformat()}
    queues = {"rep-a": [entry], "rep-b": []}
    plan = client.post(
        "/v1/calls/queue/plan", json={"as_of": at, "queues": queues}, headers=AUTH
    ).json()["plan"]
    assert plan["add"] == {"rep-b": [P1]}
    assert plan["remove"][0]["reason"] == "reassigned"
    # a closed task cannot be reassigned
    client.post(
        f"/v1/calls/tasks/{task_id}/outcome", json={"outcome": "connected", "at": at}, headers=AUTH
    )
    assert client.post(url, json={"rep_id": "rep-c", "at": at}, headers=AUTH).status_code == 409


def test_commit_after_the_task_closed_still_writes_so_the_entry_can_be_removed(client):
    task_id = open_task(client)
    req = {"as_of": T0.isoformat(), "queues": {"rep-a": []}}
    rows = client.post("/v1/calls/queue/plan", json=req, headers=AUTH).json()["plan"]["map_upserts"]
    post_events(client, item("u1", kind="unsubscribe", at=T0 + timedelta(minutes=5)))
    r = client.post("/v1/calls/queue/commit", json={"rows": rows}, headers=AUTH).json()
    assert r["written"] == [P1]
    entry = {"id": 11, "number": P1, "called": False, "created_at": T0.isoformat()}
    later = {"as_of": (T0 + timedelta(minutes=10)).isoformat(), "queues": {"rep-a": [entry]}}
    plan = client.post("/v1/calls/queue/plan", json=later, headers=AUTH).json()["plan"]
    assert plan["foreign"] == []
    assert plan["remove"] == [
        {"rep_id": "rep-a", "entry_id": 11, "phone": P1, "reason": "task_closed"}
    ]
    assert client.get(f"/v1/calls/tasks/{task_id}", headers=AUTH).json()["state"] == "cancelled"
