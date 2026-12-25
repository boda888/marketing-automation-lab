import json
from datetime import UTC, datetime, timedelta

import pytest
from calls import CallStore
from calls.api import app_from_env, create_app
from calls.dispositions import PayloadError, TagMap, parse_aircall, verify_token
from calls.hold import HoldPlanner
from fastapi.testclient import TestClient

T0 = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
P1 = "+442079460001"
TOKEN = "api-token"
HOOK = "aircall-hook-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
TAGS = {
    "Meeting booked": "meeting",
    "Not interested": "not_interested",
    "No answer": "no_answer",
    "Call back": "callback",
    "Do not call": "do_not_call",
}
URL = "/v1/calls/aircall/webhook"


def tag_map():
    return TagMap(TAGS, timedelta(hours=24))


@pytest.fixture
def store(tmp_path):
    with CallStore(tmp_path / "calls.db") as s:
        yield s


@pytest.fixture
def client(store):
    app = create_app(store, api_token=TOKEN, aircall_token=HOOK, tag_map=tag_map())
    return TestClient(app)


def queued_task(client, lead="lead-1", phone="+44 20 7946 0001", sequence=None):
    """Open a task and put its number in the map, as the plan/commit cycle would."""
    event = {
        "source": "instantly",
        "event_id": f"r-{lead}",
        "lead_id": lead,
        "kind": "reply",
        "reply_class": "interested",
        "at": T0.isoformat(),
    }
    item = {"event": event, "lead": {"lead_id": lead, "phone": phone, "owner_rep": "rep-a"}}
    if sequence is not None:
        item["sequence"] = sequence
    r = client.post("/v1/calls/events", json={"items": [item]}, headers=AUTH).json()
    task_id = r["decisions"][0]["task"]["task_id"]
    plan_req = {"as_of": T0.isoformat(), "queues": {"rep-a": []}}
    rows = client.post("/v1/calls/queue/plan", json=plan_req, headers=AUTH).json()["plan"]
    client.post("/v1/calls/queue/commit", json={"rows": rows["map_upserts"]}, headers=AUTH)
    return task_id


def hook(tags, call_id=501, event="call.tagged", raw="+44 20 7946 0001", minutes=60, **kw):
    ended = int((T0 + timedelta(minutes=minutes)).timestamp())
    data = {
        "id": call_id,
        "direction": "outbound",
        "raw_digits": raw,
        "ended_at": ended,
        "tags": [{"id": i + 1, "name": name} for i, name in enumerate(tags)],
    }
    data.update(kw)
    return {
        "resource": "call",
        "event": event,
        "timestamp": ended + 5,
        "token": HOOK,
        "data": data,
    }


def post(client, payload):
    r = client.post(URL, json=payload)
    assert r.status_code == 200, r.text
    return r.json()


def task(client, task_id):
    return client.get(f"/v1/calls/tasks/{task_id}", headers=AUTH).json()


def test_token_is_compared_from_the_body_not_the_bearer_header(client):
    payload = hook(["No answer"])
    payload["token"] = "wrong"
    assert client.post(URL, json=payload, headers=AUTH).status_code == 401
    del payload["token"]
    assert client.post(URL, json=payload).status_code == 401
    assert verify_token(HOOK, HOOK) and not verify_token(None, HOOK) and not verify_token(HOOK, "")


def test_intake_is_unavailable_until_configured(store):
    plain = TestClient(create_app(store, api_token=TOKEN))
    assert plain.post(URL, json=hook(["No answer"])).status_code == 503


def test_mapped_tag_closes_the_task_with_its_outcome_and_hint(client):
    task_id = queued_task(client)
    r = post(client, hook(["meeting booked "]))  # case and spacing do not matter
    assert r["action"] == "applied"
    assert r["outcome"] == "meeting" and r["sequence_hint"] == "stop"
    assert r["lead_id"] == "lead-1" and r["task_id"] == task_id
    t = task(client, task_id)
    assert t["state"] == "done" and t["outcome"] == "meeting"
    assert t["closed_at"] == (T0 + timedelta(minutes=60)).isoformat()  # call end, not receipt


def test_redelivery_is_a_duplicate_and_changes_nothing(client, store):
    queued_task(client)
    first = post(client, hook(["No answer"]))
    again = post(client, hook(["No answer"]))
    assert first["action"] == "applied" and "duplicate" not in first
    assert again == {**first, "duplicate": True}


def test_callback_tag_reschedules_the_task(client):
    task_id = queued_task(client)
    r = post(client, hook(["Call back"]))
    assert r["action"] == "callback"
    t = task(client, task_id)
    assert t["state"] == "callback"
    assert t["callback_at"] == (T0 + timedelta(minutes=60, hours=24)).isoformat()
    # a second "Call back" from another call while the task is already waiting
    r2 = post(client, hook(["Call back"], call_id=502, minutes=90))
    assert r2["action"] == "needs_review"


def test_unmapped_or_conflicting_tags_go_to_review_and_change_nothing(client):
    task_id = queued_task(client)
    r = post(client, hook(["Gatekeeper"]))
    assert r == {
        "call_id": 501,
        "event": "call.tagged",
        "action": "needs_review",
        "reason": "no mapped tag",
        "tags": ["Gatekeeper"],
    }
    r = post(client, hook(["Meeting booked", "Not interested"], call_id=502))
    assert r["action"] == "needs_review" and r["outcomes"] == ["meeting", "not_interested"]
    assert task(client, task_id)["state"] == "call"


def test_extra_unmapped_tag_is_reported_but_the_mapped_one_applies(client):
    queued_task(client)
    r = post(client, hook(["No answer", "Gatekeeper"]))
    assert r["action"] == "applied" and r["ignored_tags"] == ["Gatekeeper"]


def test_unknown_or_anonymous_number_is_unmatched(client):
    queued_task(client)
    assert post(client, hook(["No answer"], raw="+1 202 555 0199"))["action"] == "unmatched"
    assert post(client, hook(["No answer"], call_id=9, raw="anonymous"))["action"] == "unmatched"


def test_disposition_after_the_lead_unsubscribed_is_late(client):
    task_id = queued_task(client)
    unsub = {
        "source": "instantly",
        "event_id": "u1",
        "lead_id": "lead-1",
        "kind": "unsubscribe",
        "at": (T0 + timedelta(minutes=10)).isoformat(),
    }
    lead = {"lead_id": "lead-1", "phone": P1, "owner_rep": "rep-a"}
    client.post("/v1/calls/events", json={"items": [{"event": unsub, "lead": lead}]}, headers=AUTH)
    r = post(client, hook(["Meeting booked"]))
    assert r["action"] == "late" and r["task_state"] == "cancelled"
    assert task(client, task_id)["outcome"] is None


def test_do_not_call_tag_stops_the_lead_for_later_engagement(client):
    queued_task(client)
    assert post(client, hook(["Do not call"]))["sequence_hint"] == "stop"
    event = {
        "source": "instantly",
        "event_id": "r-later",
        "lead_id": "lead-1",
        "kind": "reply",
        "reply_class": "interested",
        "at": (T0 + timedelta(days=60)).isoformat(),
    }
    lead = {"lead_id": "lead-1", "phone": P1, "owner_rep": "rep-a"}
    r = client.post(
        "/v1/calls/events", json={"items": [{"event": event, "lead": lead}]}, headers=AUTH
    ).json()
    assert r["decisions"][0]["action"] == "skipped"


def test_a_tag_added_later_is_a_new_delivery(client):
    task_id = queued_task(client)
    assert post(client, hook(["Gatekeeper"]))["action"] == "needs_review"
    r = post(client, hook(["Gatekeeper", "No answer"]))
    assert r["action"] == "applied" and "duplicate" not in r
    assert task(client, task_id)["outcome"] == "no_answer"


def test_other_events_and_untagged_calls_are_acknowledged_without_change(client):
    task_id = queued_task(client)
    assert post(client, {**hook([]), "event": "call.created"}) == {
        "action": "ignored",
        "event": "call.created",
    }
    assert post(client, hook([], event="call.ended"))["action"] == "no_tags"
    assert task(client, task_id)["state"] == "call"


def test_unusable_payloads_get_200_with_rejected(client):
    bad_id = hook(["No answer"])
    bad_id["data"]["id"] = "501"
    assert post(client, bad_id) == {
        "action": "rejected",
        "reason": "data.id must be an integer call id",
    }
    no_time = hook(["No answer"], ended_at=None)
    del no_time["timestamp"]
    assert post(client, no_time)["action"] == "rejected"


def test_falls_back_to_envelope_timestamp_when_ended_at_is_missing():
    payload = hook(["No answer"], ended_at=None)
    call = parse_aircall(payload)
    assert call.at == datetime.fromtimestamp(payload["timestamp"], UTC)
    with pytest.raises(PayloadError):
        parse_aircall({**payload, "data": {**payload["data"], "tags": [{"id": 1}]}})


def test_tag_map_refuses_unknown_outcomes_and_contradictions():
    with pytest.raises(ValueError, match="unknown outcome"):
        TagMap({"Hot": "great"}, timedelta(hours=1))
    with pytest.raises(ValueError, match="two outcomes"):
        TagMap({"No answer": "no_answer", "no answer": "voicemail"}, timedelta(hours=1))
    with pytest.raises(ValueError):
        TagMap(TAGS, timedelta(0))


def test_app_from_env_needs_a_tag_map_when_the_hook_token_is_set(monkeypatch, tmp_path):
    monkeypatch.setenv("CALLS_API_TOKEN", TOKEN)
    monkeypatch.setenv("CALLS_DB_PATH", str(tmp_path / "env.db"))
    monkeypatch.setenv("CALLS_AIRCALL_WEBHOOK_TOKEN", HOOK)
    monkeypatch.delenv("CALLS_AIRCALL_TAG_MAP", raising=False)
    with pytest.raises(RuntimeError):
        app_from_env()
    monkeypatch.setenv("CALLS_AIRCALL_TAG_MAP", json.dumps(TAGS))
    app = TestClient(app_from_env())
    r = app.post(URL, json={**hook(["No answer"]), "event": "call.created"})
    assert r.json()["action"] == "ignored"


def test_failed_apply_rolls_back_and_leaves_the_key_unprocessed(store):
    def boom(engine, phone_map):
        raise RuntimeError("crash mid-apply")

    with pytest.raises(RuntimeError):
        store.once("k1", boom)
    first, result = store.once("k1", lambda e, m: {"action": "ok"})
    assert first is True and result == {"action": "ok"}
    assert store.once("k1", lambda e, m: {"action": "other"}) == (False, {"action": "ok"})


REPS = {"rep-a": 101, "rep-b": 102}


@pytest.fixture
def checked(store):
    app = create_app(store, api_token=TOKEN, aircall_token=HOOK, tag_map=tag_map(), rep_users=REPS)
    return TestClient(app)


def test_tag_from_the_tasks_own_rep_applies(checked):
    task_id = queued_task(checked)
    r = post(checked, hook(["Meeting booked"], user={"id": 101, "name": "Rep A"}))
    assert r["action"] == "applied"
    assert task(checked, task_id)["outcome"] == "meeting"


def test_tag_from_another_user_goes_to_review_and_never_closes_the_task(checked):
    task_id = queued_task(checked)
    r = post(checked, hook(["Not interested"], user={"id": 102}))
    assert r["action"] == "needs_review" and r["reason"] == "call made by another user"
    assert r["rep_id"] == "rep-a" and r["call_user_id"] == 102
    assert task(checked, task_id)["state"] == "call"
    # an Aircall user the lab does not know is just as foreign
    r = post(checked, hook(["Not interested"], call_id=502, user={"id": 999}))
    assert r["reason"] == "call made by another user"
    # the rep's own call later still applies
    r = post(checked, hook(["No answer"], call_id=503, minutes=120, user={"id": 101}))
    assert r["action"] == "applied" and task(checked, task_id)["outcome"] == "no_answer"


def test_call_without_a_user_or_rep_without_an_aircall_user_goes_to_review(checked, store):
    task_id = queued_task(checked)
    r = post(checked, hook(["No answer"]))
    assert r["action"] == "needs_review" and r["reason"] == "call has no user"
    r = post(checked, hook(["No answer"], call_id=502, user=None))
    assert r["reason"] == "call has no user"
    move = {"rep_id": "rep-z", "at": (T0 + timedelta(minutes=5)).isoformat()}
    checked.post(f"/v1/calls/tasks/{task_id}/reassign", json=move, headers=AUTH)
    r = post(checked, hook(["No answer"], call_id=503, user={"id": 101}))
    assert r["reason"] == "task's rep has no Aircall user"
    assert task(checked, task_id)["state"] == "call"


def test_task_reassigned_after_the_old_reps_call_is_not_closed_by_that_call(checked):
    task_id = queued_task(checked)
    move = {"rep_id": "rep-b", "at": (T0 + timedelta(minutes=5)).isoformat()}
    checked.post(f"/v1/calls/tasks/{task_id}/reassign", json=move, headers=AUTH)
    r = post(checked, hook(["Do not call"], user={"id": 101}))
    assert r["action"] == "needs_review" and r["rep_id"] == "rep-b"
    assert post(checked, hook(["Do not call"], call_id=502, user={"id": 102}))["action"] == (
        "applied"
    )


def test_late_and_unmatched_come_before_the_rep_check(checked):
    assert post(checked, hook(["No answer"], user={"id": 102}))["action"] == "unmatched"


def test_malformed_user_is_rejected():
    for user, reason in (("101", "data.user must be an object"), ({"id": "101"}, "user.id")):
        with pytest.raises(PayloadError, match=reason):
            parse_aircall(hook(["No answer"], user=user))
    assert parse_aircall(hook(["No answer"], user={"id": 7})).user_id == 7


def test_app_from_env_checks_the_rep_with_the_queue_sync_user_map(monkeypatch, tmp_path):
    monkeypatch.setenv("CALLS_API_TOKEN", TOKEN)
    monkeypatch.setenv("CALLS_DB_PATH", str(tmp_path / "env.db"))
    monkeypatch.setenv("CALLS_AIRCALL_WEBHOOK_TOKEN", HOOK)
    monkeypatch.setenv("CALLS_AIRCALL_TAG_MAP", json.dumps(TAGS))
    monkeypatch.setenv("CALLS_AIRCALL_API_ID", "id")
    monkeypatch.setenv("CALLS_AIRCALL_API_TOKEN", "secret")
    monkeypatch.setenv("CALLS_AIRCALL_USER_MAP", json.dumps(REPS))
    app = TestClient(app_from_env())
    queued_task(app)
    r = post(app, hook(["No answer"], user={"id": 102}))
    assert r["action"] == "needs_review" and r["reason"] == "call made by another user"


# --- e-mail holds ended by a tagged call (same transaction as the task change) ---

SEQ = {"vendor": "smartlead", "campaign_id": "101", "lead_id": "5001"}


@pytest.fixture
def held(store):
    planner = HoldPlanner(lease=timedelta(days=2), resume_delay_days=1)
    app = create_app(
        store, api_token=TOKEN, aircall_token=HOOK, tag_map=tag_map(), hold_planner=planner
    )
    return TestClient(app)


def held_task(client, store):
    task_id = queued_task(client, sequence=SEQ)
    assert [i.kind for i in store.hold_outbox()] == ["pause"]
    return task_id


def test_meeting_tag_stops_the_lead_in_the_held_campaign(held, store):
    task_id = held_task(held, store)
    r = post(held, hook(["Meeting booked"]))
    assert r["action"] == "applied" and r["task_id"] == task_id
    assert r["holds"] == [
        {"vendor": "smartlead", "campaign_id": "101", "action": "stop",
         "reason": "outcome_meeting"}
    ]  # fmt: skip
    pause, stop = store.hold_outbox()
    assert stop.kind == "stop" and stop.task_id == task_id
    hold = store.load_holds().holds[pause.ref]
    assert (hold.state, hold.end_reason) == ("stopped", "outcome_meeting")


def test_no_answer_tag_resumes_once_even_when_redelivered(held, store):
    held_task(held, store)
    first = post(held, hook(["No answer"]))
    assert first["holds"][0]["action"] == "resume"
    again = post(held, hook(["No answer"]))
    assert again == {**first, "duplicate": True}
    kinds = [i.kind for i in store.hold_outbox()]
    assert kinds == ["pause", "resume"]
    assert store.hold_outbox()[1].request["body"] == {"resume_lead_with_delay_days": 1}


def test_callback_review_and_unmatched_calls_leave_the_hold_alone(held, store):
    held_task(held, store)
    assert "holds" not in post(held, hook(["Call back"]))
    assert post(held, hook(["No answer", "Meeting booked"], call_id=502))["action"] == (
        "needs_review"
    )
    assert (
        post(held, hook(["Meeting booked"], call_id=503, raw="+44 20 7946 0999"))["action"]
        == "unmatched"
    )
    assert [i.kind for i in store.hold_outbox()] == ["pause"]
    [hold] = store.load_holds().holds.values()
    assert hold.state == "held"


def test_failed_hold_change_rolls_back_the_task_and_the_key(held, store):
    task_id = held_task(held, store)
    planner = HoldPlanner(lease=timedelta(days=2))
    at = T0 + timedelta(hours=1)

    def boom(engine, phone_map, book):
        engine.complete(task_id, "meeting", at)
        [hold] = book.holds.values()
        book.apply(*planner.on_outcome(hold, hold.ref, "meeting", at), task_id, at)
        raise RuntimeError("crash mid-apply")

    with pytest.raises(RuntimeError):
        store.once_with_holds("k1", boom)
    assert task(held, task_id)["state"] != "done"
    [hold] = store.load_holds().holds.values()
    assert hold.state == "held" and [i.kind for i in store.hold_outbox()] == ["pause"]
    first, result = store.once_with_holds("k1", lambda e, m, b: {"action": "ok"})
    assert first is True and result == {"action": "ok"}
    assert store.once_with_holds("k1", lambda e, m, b: {}) == (False, {"action": "ok"})
