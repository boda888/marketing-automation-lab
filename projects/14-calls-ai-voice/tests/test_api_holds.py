"""E-mail holds through the API: events open them, outcomes / stops end them, relay routes."""

from datetime import UTC, datetime, timedelta

import pytest
from calls import CallStore
from calls.api import app_from_env, create_app, hold_planner_from_env
from calls.hold import HoldPlanner, relay_result
from fastapi.testclient import TestClient

T0 = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)
TOKEN = "s3cret-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
SEQ = {"vendor": "smartlead", "campaign_id": "101", "lead_id": "5001"}


def item(eid, kind="reply", at=T0, sequence=SEQ, **kw):
    event = {"source": "smartlead", "event_id": eid, "lead_id": "lead-1", "kind": kind}
    event["at"] = at.isoformat()
    if kind == "reply":
        event["reply_class"] = kw.pop("reply_class", "interested")
    out = {
        "event": event,
        "lead": {"lead_id": "lead-1", "phone": "+44 20 7946 0001", "owner_rep": "rep-a"},
    }
    if sequence is not None:
        out["sequence"] = sequence
    return out


@pytest.fixture
def store(tmp_path):
    with CallStore(tmp_path / "calls.db") as s:
        yield s


@pytest.fixture
def client(store):
    planner = HoldPlanner(lease=timedelta(days=2), resume_delay_days=1)
    return TestClient(create_app(store, api_token=TOKEN, hold_planner=planner))


def post(client, path, body=None):
    return client.post(path, json=body, headers=AUTH)


def open_task(client):
    r = post(client, "/v1/calls/events", {"items": [item("r1")]})
    assert r.status_code == 200, r.text
    [d] = r.json()["decisions"]
    assert d["action"] == "created"
    return d


def test_created_task_holds_and_queues_the_pause(client, store):
    d = open_task(client)
    assert d["hold"] == {"action": "pause", "reason": "call_task_open"}
    holds = client.get("/v1/calls/holds", headers=AUTH).json()
    assert holds["count"] == 1 and holds["holds"][0]["state"] == "held"
    [queued] = client.get("/v1/calls/holds/outbox", headers=AUTH).json()["items"]
    assert queued["request"]["path"] == "/campaigns/101/leads/5001/pause"
    assert queued["task_id"] == d["task"]["task_id"]


def test_appended_event_for_the_same_campaign_does_not_pause_twice(client, store):
    open_task(client)
    r = post(client, "/v1/calls/events", {"items": [item("r2", at=T0 + timedelta(hours=1))]})
    [d] = r.json()["decisions"]
    assert d["action"] == "appended" and d["hold"]["reason"] == "already_held"
    assert len(store.hold_outbox()) == 1


def test_no_sequence_or_bad_vendor(client, store):
    r = post(client, "/v1/calls/events", {"items": [item("r1", sequence=None)]})
    assert "hold" not in r.json()["decisions"][0]
    bad = item("r2", sequence={**SEQ, "vendor": "outreach"})
    r = post(client, "/v1/calls/events", {"items": [bad]})
    assert r.json()["rejected"][0]["reason"].startswith("unknown sequencer")
    assert store.hold_outbox() == []


def test_voicemail_outcome_resumes_in_the_same_transaction(client, store):
    task_id = open_task(client)["task"]["task_id"]
    r = post(
        client,
        f"/v1/calls/tasks/{task_id}/outcome",
        {"outcome": "voicemail", "at": (T0 + timedelta(hours=2)).isoformat()},
    )
    assert r.status_code == 200, r.text
    assert r.json()["holds"] == [
        {"vendor": "smartlead", "campaign_id": "101", "action": "resume",
         "reason": "outcome_voicemail"}
    ]  # fmt: skip
    pause, resume = store.hold_outbox()
    assert resume.request["body"] == {"resume_lead_with_delay_days": 1}
    assert store.load_holds().holds[pause.ref].state == "released"


def test_meeting_after_the_lease_ran_out_still_stops_the_lead(client, store):
    task_id = open_task(client)["task"]["task_id"]
    r = post(client, "/v1/calls/holds/expire", {"as_of": (T0 + timedelta(days=2)).isoformat()})
    assert r.json()["expired"] == 1
    r = post(
        client,
        f"/v1/calls/tasks/{task_id}/outcome",
        {"outcome": "meeting", "at": (T0 + timedelta(days=3)).isoformat()},
    )
    assert r.json()["holds"][0]["action"] == "stop"
    kinds = [i.kind for i in store.hold_outbox()]
    assert kinds == ["pause", "resume", "stop"]


def test_failed_outcome_writes_no_hold_change(client, store):
    task_id = open_task(client)["task"]["task_id"]
    r = post(
        client, f"/v1/calls/tasks/{task_id}/outcome", {"outcome": "nope", "at": T0.isoformat()}
    )
    assert r.status_code == 422
    assert [i.kind for i in store.hold_outbox()] == ["pause"]
    assert post(client, "/v1/calls/tasks/nope/outcome", {"outcome": "meeting",
                "at": T0.isoformat()}).status_code == 404  # fmt: skip


def test_stop_fact_ends_the_hold_without_a_vendor_call(client, store):
    open_task(client)
    stop = item("u1", kind="unsubscribe", at=T0 + timedelta(hours=1), sequence=None)
    [d] = post(client, "/v1/calls/events", {"items": [stop]}).json()["decisions"]
    assert d["action"] == "cancelled"
    [hold] = store.load_holds().holds.values()
    assert (hold.state, hold.end_reason) == ("stopped", "task_cancelled_by_stop_fact")
    assert [i.kind for i in store.hold_outbox()] == ["pause"]


def test_relay_claims_and_reports_results(client, store):
    open_task(client)
    r = post(client, "/v1/calls/holds/outbox/claim", {"limit": 10})
    [claimed] = r.json()["items"]
    assert claimed["attempts"] == 1
    again = post(client, "/v1/calls/holds/outbox/claim")
    assert again.json()["count"] == 0
    url = f"/v1/calls/holds/outbox/{claimed['id']}/result"
    assert post(client, url, {"result": "ok"}).status_code == 422
    done = post(client, url, {"result": "sent"})
    assert done.status_code == 200 and done.json()["state"] == "sent"
    assert post(client, url, {"result": "failed"}).status_code == 409
    assert post(client, "/v1/calls/holds/outbox/999/result", {"result": "sent"}).status_code == 404
    sent = client.get("/v1/calls/holds/outbox?state=sent", headers=AUTH).json()
    assert sent["count"] == 1
    assert client.get("/v1/calls/holds/outbox?state=x", headers=AUTH).status_code == 422


def test_hold_routes_are_off_without_a_planner_and_need_auth(store):
    off = TestClient(create_app(store, api_token=TOKEN))
    assert off.get("/v1/calls/holds", headers=AUTH).status_code == 503
    assert off.post("/v1/calls/holds/outbox/claim", headers=AUTH).status_code == 503
    r = off.post("/v1/calls/events", json={"items": [item("r1")]}, headers=AUTH)
    assert "hold" not in r.json()["decisions"][0]
    assert store.hold_outbox() == []
    on = TestClient(create_app(store, api_token=TOKEN, hold_planner=HoldPlanner()))
    assert on.get("/v1/calls/holds").status_code == 401


def test_hold_planner_from_env():
    assert hold_planner_from_env({}) is None
    every = hold_planner_from_env({"CALLS_HOLD_CAMPAIGNS": "*"})
    assert every.enabled is None and every.lease == timedelta(hours=48)
    some = hold_planner_from_env(
        {"CALLS_HOLD_CAMPAIGNS": "101, 102", "CALLS_HOLD_LEASE_HOURS": "24",
         "CALLS_HOLD_RESUME_DELAY_DAYS": "1"}
    )  # fmt: skip
    assert some.enabled == {"101", "102"} and some.lease == timedelta(hours=24)
    assert some.resume_delay_days == 1
    with pytest.raises(RuntimeError, match="no campaign"):
        hold_planner_from_env({"CALLS_HOLD_CAMPAIGNS": " , "})
    with pytest.raises(RuntimeError, match="misconfigured"):
        hold_planner_from_env({"CALLS_HOLD_CAMPAIGNS": "*", "CALLS_HOLD_LEASE_HOURS": "0"})


def test_app_from_env_turns_holds_on(monkeypatch, tmp_path):
    monkeypatch.setenv("CALLS_API_TOKEN", TOKEN)
    monkeypatch.setenv("CALLS_DB_PATH", str(tmp_path / "env.db"))
    monkeypatch.setenv("CALLS_HOLD_CAMPAIGNS", "101")
    app = TestClient(app_from_env())
    assert app.get("/v1/calls/holds", headers=AUTH).json() == {"holds": [], "count": 0}


@pytest.mark.parametrize(
    ("status", "result"),
    [(200, "sent"), (204, "sent"), (None, "retry"), (408, "retry"), (425, "retry"),
     (429, "retry"), (500, "retry"), (503, "retry"), (400, "failed"), (401, "failed"),
     (404, "failed"), (422, "failed"), (302, "failed")],
)  # fmt: skip
def test_relay_result_classifies_vendor_answers(status, result):
    assert relay_result(status) == result


def test_relay_result_rejects_non_status_values():
    for bad in (0, 99, 600):
        with pytest.raises(ValueError):
            relay_result(bad)


def test_result_route_classifies_a_vendor_status(client, store):
    open_task(client)
    [claimed] = post(client, "/v1/calls/holds/outbox/claim").json()["items"]
    url = f"/v1/calls/holds/outbox/{claimed['id']}/result"
    assert post(client, url, {}).status_code == 422  # neither field
    both = {"result": "sent", "status_code": 200}
    assert post(client, url, both).status_code == 422
    assert post(client, url, {"status_code": 700}).status_code == 422
    lost = post(client, url, {"status_code": None, "error": "no answer"})
    assert lost.status_code == 200 and lost.json()["state"] == "pending"  # null = no answer
    [again] = post(client, "/v1/calls/holds/outbox/claim").json()["items"]
    r = post(client, url, {"status_code": 429, "error": "HTTP 429"})
    assert (again["id"], r.json()["state"], r.json()["attempts"]) == (claimed["id"], "pending", 2)
    post(client, "/v1/calls/holds/outbox/claim")
    done = post(client, url, {"status_code": 200})
    assert done.json()["state"] == "sent" and done.json()["last_error"] is None


def test_result_route_fails_a_refused_request(client, store):
    open_task(client)
    [claimed] = post(client, "/v1/calls/holds/outbox/claim").json()["items"]
    url = f"/v1/calls/holds/outbox/{claimed['id']}/result"
    r = post(client, url, {"status_code": 404, "error": "HTTP 404"})
    assert (r.json()["state"], r.json()["last_error"]) == ("failed", "HTTP 404")
