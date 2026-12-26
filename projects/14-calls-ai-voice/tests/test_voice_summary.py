"""Aircall `ai_voice_agent.summary` (intake answers -> stop outcomes) and `.escalated`
(evidence only) on the shared webhook route."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from calls import CallStore, EngagementEvent, Lead
from calls.api import app_from_env, create_app
from calls.dispositions import PayloadError
from calls.voice import FakeVoiceProvider, VoiceDispatcher
from calls.voice_batch import dispatch_due
from calls.voice_intake import EndReasonMap, SummaryMap, parse_ai_voice
from fastapi.testclient import TestClient

T0 = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
P1 = "+442079460001"
VOICE = "ai-voice"
AGENT = "agent-1"
TOKEN = "api-token-0123456789"
HOOK = "hook-token-abcdef"
CALL = 9001
END_MAP = {"answered": "connected", "disconnected": "callback"}
SUMMARY = {
    "Book_Meeting": {"yes": "meeting"},
    "interested": {"no": "not_interested", "false": "not_interested"},
    "do_not_call": {"true": "do_not_call", "yes": "do_not_call"},
}


def unix(at: datetime) -> int:
    return int(at.timestamp())


def ai(event: str, *, call_id: int = CALL, at: datetime = T0 + timedelta(minutes=1), **extra):
    data: dict = {
        "id": call_id,
        "call_id": call_id,
        "call_uuid": f"uuid-{call_id}",
        "ai_voice_agent_id": AGENT,
        "ai_voice_agent_name": "Qualifier",
        "ai_voice_agent_session_id": "sess-1",
        "number_id": 42,
        "created_at": unix(at),
    }
    if event in ("ai_voice_agent.started", "ai_voice_agent.ended"):
        data.update(external_caller_number=P1, aircall_number="+442079460999")
        data["started_at"] = unix(at)
    if event == "ai_voice_agent.ended":
        data["ended_at"] = unix(at + timedelta(minutes=2))
    data.update(extra)
    return {"event": event, "token": HOOK, "timestamp": unix(at), "data": data}


def summary(answers, **kw):
    return ai("ai_voice_agent.summary", at=T0 + timedelta(minutes=4), extracted_data=answers, **kw)


@pytest.fixture
def store(tmp_path):
    with CallStore(str(tmp_path / "calls.db")) as s:
        yield s


def client_for(store, provider, summary_map=SUMMARY, end_map=END_MAP) -> TestClient:
    sm = SummaryMap(summary_map) if summary_map is not None else None
    em = EndReasonMap(end_map, timedelta(hours=24)) if end_map is not None else None
    return TestClient(
        create_app(
            store,
            TOKEN,
            aircall_token=HOOK,
            voice=VoiceDispatcher(provider, AGENT),
            voice_rep=VOICE,
            end_reasons=em,
            summary_map=sm,
        )
    )


def placed_and_started(store) -> tuple[TestClient, FakeVoiceProvider, str]:
    provider = FakeVoiceProvider()
    with store.engine() as eng:
        ev = EngagementEvent("instantly", "r-l1", "l1", "reply", T0, reply_class="interested")
        task_id = eng.ingest(ev, Lead("l1", P1, VOICE)).task.task_id
    assert dispatch_due(store, VoiceDispatcher(provider, AGENT), VOICE, T0)["counts"] == {
        "created": 1
    }
    client = client_for(store, provider)
    assert post(client, ai("ai_voice_agent.started")).json()["action"] == "recorded"
    return client, provider, task_id


def post(client, payload):
    return client.post("/v1/calls/aircall/webhook", json=payload)


def task(store, task_id):
    return store.load_engine().tasks[task_id]


# -- map ---------------------------------------------------------------------------------
def test_summary_map_validates_and_resolves_answers():
    with pytest.raises(ValueError, match="expected one of"):
        SummaryMap({"q": {"yes": "connected"}})  # only stop outcomes
    with pytest.raises(ValueError, match="non-empty"):
        SummaryMap({"q": {}})
    with pytest.raises(ValueError, match="given twice"):
        SummaryMap({"Q": {"a": "meeting"}, " q ": {"b": "meeting"}})
    with pytest.raises(ValueError, match="two outcomes"):
        SummaryMap({"q": {"Yes": "meeting", "yes ": "not_interested"}})
    m = SummaryMap(SUMMARY)
    assert m.outcome({"book_meeting": " YES "}) == ("meeting", "")
    assert m.outcome({"interested": False}) == ("not_interested", "")
    assert m.outcome({"Do_Not_Call": True, "book_meeting": "yes"}) == ("do_not_call", "")
    assert m.outcome({"book_meeting": "yes", "interested": "no"})[0] is None
    assert m.outcome({"book_meeting": "yes", "interested": "no"})[1].startswith("conflicting")
    assert m.outcome({"book_meeting": ["yes"], "name": "Jo"}) == (None, "no mapped answer")
    assert m.outcome(None) == (None, "no answers") and m.outcome({}) == (None, "no answers")


def test_parse_summary_and_escalated():
    s = parse_ai_voice(summary({"book_meeting": "yes"}))
    assert (s.event, s.call_id, s.number) == ("summary", "9001", None)
    assert s.answers == {"book_meeting": "yes"} and s.key == "aircall_ai:9001:summary"
    assert parse_ai_voice(summary(None)).answers is None
    e = parse_ai_voice(ai("ai_voice_agent.escalated", escalation_reason="  " + "x" * 300))
    assert e.event == "escalated" and e.escalation_reason == "x" * 200
    with pytest.raises(PayloadError, match="extracted_data"):
        parse_ai_voice(summary(["yes"]))
    with pytest.raises(PayloadError, match="escalation_reason"):
        parse_ai_voice(ai("ai_voice_agent.escalated", escalation_reason=3))


# -- route -------------------------------------------------------------------------------
def test_summary_meeting_closes_the_open_task_and_ended_is_late(store):
    client, _, task_id = placed_and_started(store)
    r = post(client, summary({"book_meeting": "Yes", "email": "jo@acme.example"})).json()
    assert r["action"] == "applied" and r["outcome"] == "meeting"
    assert r["sequence_hint"] == "stop" and r["answer_keys"] == ["book_meeting", "email"]
    assert "jo@acme.example" not in json.dumps(r)  # answer values are never echoed
    assert (task(store, task_id).state, task(store, task_id).outcome) == ("done", "meeting")
    ended = post(client, ai("ai_voice_agent.ended", call_end_reason="answered")).json()
    assert ended["action"] == "late"  # the weaker end reason does not overwrite the meeting
    assert task(store, task_id).outcome == "meeting"
    again = post(client, summary({"book_meeting": "Yes"})).json()
    assert again["duplicate"] is True and again["action"] == "applied"


def test_stop_answer_after_a_weaker_end_reason_stops_the_lead(store):
    client, _, task_id = placed_and_started(store)
    assert (
        post(client, ai("ai_voice_agent.ended", call_end_reason="answered")).json()["action"]
        == "applied"
    )
    r = post(client, summary({"interested": "no"})).json()
    assert r["action"] == "stopped" and r["task_outcome"] == "connected"
    assert r["sequence_hint"] == "stop"
    eng = store.load_engine()
    assert eng.tasks[task_id].outcome == "connected"  # the closed task is not rewritten
    assert eng.stop_reason("l1") == "ai voice summary not_interested"
    with store.engine() as eng:  # a new reply never opens a task for the stopped lead
        ev = EngagementEvent("instantly", "r-2", "l1", "reply", T0 + timedelta(days=30),
                             reply_class="interested")  # fmt: skip
        assert eng.ingest(ev, Lead("l1", P1, VOICE)).action == "skipped"


def test_meeting_on_a_reassigned_task_is_left_to_a_person(store):
    client, _, task_id = placed_and_started(store)
    with store.engine() as eng:
        eng.reassign(task_id, "rep-anna", T0 + timedelta(minutes=3))
    r = post(client, summary({"book_meeting": "yes"})).json()
    assert r["action"] == "needs_review" and r["reason"] == "task no longer on the voice rep"
    assert task(store, task_id).state == "call"


def test_do_not_call_on_an_open_reassigned_task(store):
    client, _, task_id = placed_and_started(store)
    with store.engine() as eng:
        eng.reassign(task_id, "rep-anna", T0 + timedelta(minutes=3))
    r = post(client, summary({"book_meeting": "yes", "do_not_call": True})).json()
    assert r["action"] == "applied" and r["outcome"] == "do_not_call"
    t = task(store, task_id)
    assert (t.state, t.outcome) == ("done", "do_not_call")
    assert store.load_engine().stop_reason("l1") == "call outcome do_not_call"


def test_conflicting_unmapped_and_unconfigured_summaries_change_nothing(store):
    client, provider, task_id = placed_and_started(store)
    r = post(client, summary({"book_meeting": "yes", "interested": "no"})).json()
    assert r["action"] == "needs_review" and r["reason"].startswith("conflicting")
    r = post(client, summary({"budget": "10k"}, call_id=CALL)).json()
    assert r["duplicate"] is True  # dedupe is per call + event
    assert task(store, task_id).state == "call"
    bare = client_for(store, provider, summary_map=None)
    r = post(bare, ai("ai_voice_agent.summary", call_id=CALL + 5, extracted_data={})).json()
    assert r["action"] == "unmatched"  # no number in a summary: joins by call id only


def test_summary_without_a_map_is_recorded(store):
    provider = FakeVoiceProvider()
    with store.engine() as eng:
        ev = EngagementEvent("instantly", "r-l1", "l1", "reply", T0, reply_class="interested")
        task_id = eng.ingest(ev, Lead("l1", P1, VOICE)).task.task_id
    dispatch_due(store, VoiceDispatcher(provider, AGENT), VOICE, T0)
    client = client_for(store, provider, summary_map=None)
    post(client, ai("ai_voice_agent.started"))
    r = post(client, summary({"book_meeting": "yes"})).json()
    assert r["action"] == "recorded" and r["reason"] == "no summary map"
    assert task(store, task_id).state == "call"


def test_escalated_keeps_the_reason_and_leaves_the_task_to_the_tag(store):
    client, _, task_id = placed_and_started(store)
    r = post(client, ai("ai_voice_agent.escalated", escalation_reason="asked for a human"))
    body = r.json()
    assert body["action"] == "escalated" and body["escalation_reason"] == "asked for a human"
    a = store.voice_attempts()[0]
    assert a.escalation_reason == "asked for a human" and a.state == "in_progress"
    assert task(store, task_id).state == "call"
    listed = client.get("/v1/calls/voice/attempts", headers={"Authorization": f"Bearer {TOKEN}"})
    assert listed.json()["attempts"][0]["escalation_reason"] == "asked for a human"
    early = post(client, ai("ai_voice_agent.escalated", call_id=CALL + 1)).json()
    assert early["action"] == "unmatched"


def test_summary_map_needs_voice_and_reads_from_env(store, monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="summary map"):
        create_app(store, TOKEN, summary_map=SummaryMap(SUMMARY))
    monkeypatch.setenv("CALLS_API_TOKEN", TOKEN)
    monkeypatch.setenv("CALLS_DB_PATH", str(tmp_path / "env.db"))
    monkeypatch.setenv("CALLS_VOICE_SUMMARY_MAP", json.dumps(SUMMARY))
    with pytest.raises(RuntimeError, match="AI voice is not"):
        app_from_env()


# -- summary / escalated before the attempt has its call id --------------------------------
def placed(store) -> tuple[TestClient, FakeVoiceProvider, str]:
    provider = FakeVoiceProvider()
    with store.engine() as eng:
        ev = EngagementEvent("instantly", "r-l1", "l1", "reply", T0, reply_class="interested")
        task_id = eng.ingest(ev, Lead("l1", P1, VOICE)).task.task_id
    dispatch_due(store, VoiceDispatcher(provider, AGENT), VOICE, T0)
    return client_for(store, provider), provider, task_id


def test_summary_before_started_is_parked_then_applied_when_started_arrives(store):
    client, _, task_id = placed(store)
    early = post(client, summary({"book_meeting": "yes"})).json()
    assert early["action"] == "deferred" and early["reason"].startswith("no attempt has")
    assert task(store, task_id).state == "call"
    again = post(client, summary({"book_meeting": "yes"})).json()  # Aircall redelivers
    assert again["action"] == "deferred"
    assert [n for _, _, n in store.deferred_voice_events()] == [2]
    started = post(client, ai("ai_voice_agent.started")).json()
    assert started["action"] == "recorded"
    assert started["replayed"]["counts"] == {"applied": 1}
    [applied] = started["replayed"]["results"]
    assert applied["event"] == "summary" and applied["outcome"] == "meeting"
    assert task(store, task_id).outcome == "meeting"
    assert store.deferred_voice_events() == []
    assert post(client, summary({"book_meeting": "yes"})).json()["duplicate"] is True


def test_escalated_before_ended_keeps_its_reason_on_the_attempt(store):
    client, _, _ = placed(store)
    early = post(client, ai("ai_voice_agent.escalated", escalation_reason="wants a human"))
    assert early.json()["action"] == "deferred"
    r = post(client, ai("ai_voice_agent.ended", call_end_reason="escalated")).json()
    assert r["replayed"]["results"][0]["action"] == "escalated"
    assert store.voice_attempts()[0].escalation_reason == "wants a human"


def test_parked_event_waits_at_most_the_window_then_is_unmatched(store):
    _, provider, _ = placed(store)
    event = parse_ai_voice(summary({"book_meeting": "yes"}, call_id=CALL + 7))
    first, r = store.apply_voice_webhook(event, provider.name, VOICE, None, T0)
    assert first and r["action"] == "deferred"
    soon = store.replay_deferred_voice(provider.name, VOICE, None, T0 + timedelta(minutes=30))
    assert soon["counts"] == {"deferred": 1}
    late = store.replay_deferred_voice(provider.name, VOICE, None, T0 + timedelta(hours=2))
    assert late["counts"] == {"unmatched": 1} and store.deferred_voice_events() == []
    assert store.apply_voice_webhook(event, provider.name, VOICE, None, T0)[0] is False


def test_replay_for_one_call_leaves_other_parked_calls(store):
    _, provider, _ = placed(store)
    a = parse_ai_voice(summary({"book_meeting": "yes"}, call_id=CALL + 1))
    b = parse_ai_voice(summary({"book_meeting": "yes"}, call_id=CALL + 2))
    for ev in (a, b):
        store.apply_voice_webhook(ev, provider.name, VOICE, None, T0)
    one = store.replay_deferred_voice(provider.name, VOICE, None, T0, call_id=str(CALL + 2))
    assert [r["call_id"] for r in one["results"]] == [str(CALL + 2)]
    assert [n for _, _, n in store.deferred_voice_events()] == [1, 2]


def test_no_attempt_waiting_for_a_call_id_means_unmatched_at_once(store):
    _, provider, _ = placed(store)
    with store._write() as db:  # the only attempt is final: nothing can adopt the call
        db.execute("UPDATE voice_attempts SET doc = json_set(doc, '$.state', 'failed')")
    assert store.voice_attempts()[0].state == "failed"
    event = parse_ai_voice(summary({"book_meeting": "yes"}))
    assert store.apply_voice_webhook(event, provider.name, VOICE, None, T0)[1]["action"] == (
        "unmatched"
    )
    assert store.deferred_voice_events() == []
