"""E-mail holds ended by Aircall AI-voice outcomes (`ai_voice_agent.ended` end reason,
`.summary` answers) in the same transaction as the task change, the webhook's dedupe key
and the deferred-event replay."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from calls import CallStore, EngagementEvent, Lead
from calls.api import create_app
from calls.hold import HoldPlanner, SequenceRef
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
END_MAP = {"answered": "connected", "disconnected": "callback", "caller_hung_up": "meeting"}
SUMMARY = {"book_meeting": {"yes": "meeting"}, "interested": {"no": "not_interested"}}
REF = SequenceRef("smartlead", "101", "5001")
LEMLIST = SequenceRef("lemlist", "camp_7", "lea_9")


def unix(at: datetime) -> int:
    return int(at.timestamp())


def ai(event: str, at: datetime = T0 + timedelta(minutes=1), **extra) -> dict:
    data: dict = {
        "id": CALL,
        "call_id": CALL,
        "ai_voice_agent_id": AGENT,
        "created_at": unix(at),
    }
    if event in ("ai_voice_agent.started", "ai_voice_agent.ended"):
        data.update(external_caller_number=P1, started_at=unix(at))
    if event == "ai_voice_agent.ended":
        data["ended_at"] = unix(at + timedelta(minutes=2))
    data.update(extra)
    return {"event": event, "token": HOOK, "data": data}


def ended(reason: str) -> dict:
    return ai("ai_voice_agent.ended", call_end_reason=reason)


def summary(answers: dict, call_id: int = CALL) -> dict:
    payload = ai("ai_voice_agent.summary", at=T0 + timedelta(minutes=4), extracted_data=answers)
    payload["data"].update(id=call_id, call_id=call_id)
    return payload


@pytest.fixture
def store(tmp_path):
    with CallStore(str(tmp_path / "calls.db")) as s:
        yield s


PLANNER = HoldPlanner(lease=timedelta(days=2), resume_delay_days=1)


def held_voice_task(store, refs=(REF,)) -> tuple[FakeVoiceProvider, str]:
    """A CALL task on the voice rep with e-mail holds, dispatched to the AI agent."""
    provider = FakeVoiceProvider()
    with store.engine_and_holds() as (eng, book):
        ev = EngagementEvent("smartlead", "r-l1", "l1", "reply", T0, reply_class="interested")
        task_id = eng.ingest(ev, Lead("l1", P1, VOICE)).task.task_id
        for ref in refs:
            hold, action = PLANNER.on_task_open(task_id, ref, T0, book.get(ref))
            book.apply(hold, action, task_id, T0)
    counts = dispatch_due(store, VoiceDispatcher(provider, AGENT), VOICE, T0)["counts"]
    assert counts == {"created": 1}
    return provider, task_id


def client_for(store, provider, planner=PLANNER) -> TestClient:
    return TestClient(
        create_app(
            store,
            TOKEN,
            aircall_token=HOOK,
            voice=VoiceDispatcher(provider, AGENT),
            voice_rep=VOICE,
            end_reasons=EndReasonMap(END_MAP, timedelta(hours=24)),
            summary_map=SummaryMap(SUMMARY),
            hold_planner=planner,
        )
    )


def post(client, payload) -> dict:
    r = client.post("/v1/calls/aircall/webhook", json=payload)
    assert r.status_code == 200, r.text
    return r.json()


def kinds(store) -> list[str]:
    return [i.kind for i in store.hold_outbox()]


def hold_state(store, ref=REF) -> tuple[str, str | None]:
    h = store.load_holds().holds[ref]
    return h.state, h.end_reason


def test_end_reason_that_closes_the_task_resumes_the_held_lead_once(store):
    provider, task_id = held_voice_task(store)
    client = client_for(store, provider)
    assert "holds" not in post(client, ai("ai_voice_agent.started"))
    first = post(client, ended("answered"))
    assert first["action"] == "applied" and first["outcome"] == "connected"
    assert first["holds"] == [
        {"vendor": "smartlead", "campaign_id": "101", "action": "resume",
         "reason": "outcome_connected"}
    ]  # fmt: skip
    assert post(client, ended("answered")) == {**first, "duplicate": True}
    assert kinds(store) == ["pause", "resume"]
    resume = store.hold_outbox()[1]
    assert resume.task_id == task_id
    assert resume.request["body"] == {"resume_lead_with_delay_days": 1}
    assert hold_state(store) == ("released", "outcome_connected")


def test_stop_end_reason_stops_every_campaign_the_task_held(store):
    provider, _ = held_voice_task(store, refs=(REF, LEMLIST))
    r = post(client_for(store, provider), ended("caller_hung_up"))
    assert [(h["vendor"], h["action"]) for h in r["holds"]] == [
        ("lemlist", "stop"),
        ("smartlead", "stop"),
    ]
    paths = [i.request["path"] for i in store.hold_outbox() if i.kind == "stop"]
    assert paths == ["/leads/pause/lea_9", "/campaigns/101/leads/5001/unsubscribe"]
    assert hold_state(store) == ("stopped", "outcome_meeting")


def test_callback_and_review_end_reasons_leave_the_hold_alone(store):
    provider, _ = held_voice_task(store)
    client = client_for(store, provider)
    r = post(client, ended("disconnected"))
    assert r["action"] == "callback" and "holds" not in r
    assert kinds(store) == ["pause"] and hold_state(store) == ("held", None)


def test_unmapped_end_reason_goes_to_review_with_the_hold_kept(store):
    provider, _ = held_voice_task(store)
    r = post(client_for(store, provider), ended("escalated"))
    assert r["action"] == "needs_review" and "holds" not in r
    assert kinds(store) == ["pause"]


def test_summary_meeting_on_an_open_task_stops_the_lead_in_the_campaign(store):
    provider, _ = held_voice_task(store)
    client = client_for(store, provider)
    post(client, ai("ai_voice_agent.started"))
    r = post(client, summary({"book_meeting": "yes"}))
    assert r["action"] == "applied" and r["holds"][0]["action"] == "stop"
    assert kinds(store) == ["pause", "stop"]
    assert hold_state(store) == ("stopped", "outcome_meeting")


def test_summary_after_a_weaker_close_stops_the_resumed_lead(store):
    """`ended` closed the task as connected (resume queued); the summary then says
    not interested: the lead is stopped in the campaign it was resumed in."""
    provider, _ = held_voice_task(store)
    client = client_for(store, provider)
    post(client, ended("answered"))
    r = post(client, summary({"interested": "no"}))
    assert r["action"] == "stopped"
    assert r["holds"] == [
        {"vendor": "smartlead", "campaign_id": "101", "action": "stop",
         "reason": "outcome_not_interested"}
    ]  # fmt: skip
    assert kinds(store) == ["pause", "resume", "stop"]
    # the hold keeps the first end (released); the stop request is what changes the lead
    assert hold_state(store) == ("released", "outcome_connected")
    assert post(client, summary({"interested": "no"}))["duplicate"] is True
    assert kinds(store) == ["pause", "resume", "stop"]


def test_summary_after_a_stop_close_is_late_and_queues_nothing(store):
    provider, _ = held_voice_task(store)
    client = client_for(store, provider)
    post(client, ended("caller_hung_up"))  # meeting
    r = post(client, summary({"interested": "no"}))
    assert r["action"] == "late" and "holds" not in r
    assert kinds(store) == ["pause", "stop"]


def test_unmatched_or_unmapped_summary_leaves_the_hold_alone(store):
    provider, _ = held_voice_task(store)
    client = client_for(store, provider)
    # a summary only joins by call id: before `started` gave the attempt one it is unmatched
    assert post(client, summary({"book_meeting": "yes"}, call_id=9002))["action"] == "unmatched"
    post(client, ai("ai_voice_agent.started"))
    assert post(client, summary({"book_meeting": "maybe"}))["action"] == "recorded"
    assert kinds(store) == ["pause"] and hold_state(store) == ("held", None)


def test_without_a_planner_holds_are_untouched(store):
    provider, _ = held_voice_task(store)
    client = TestClient(
        create_app(
            store,
            TOKEN,
            aircall_token=HOOK,
            voice=VoiceDispatcher(provider, AGENT),
            voice_rep=VOICE,
            end_reasons=EndReasonMap(END_MAP, timedelta(hours=24)),
        )
    )
    r = post(client, ended("answered"))
    assert r["action"] == "applied" and "holds" not in r
    assert kinds(store) == ["pause"]


def test_deferred_end_is_replayed_once_and_ends_the_hold_once(store):
    provider, _ = held_voice_task(store)
    key = store.voice_attempts()[0].idempotency_key
    with store._write() as db:  # a dispatch is sending this attempt right now
        db.execute("UPDATE voice_attempts SET claim_until = ? WHERE idempotency_key = ?",
                   ((T0 + timedelta(hours=1)).timestamp(), key))  # fmt: skip
    event = parse_ai_voice(ended("answered"))
    end_map = EndReasonMap(END_MAP, timedelta(hours=24))
    first, r = store.apply_voice_webhook(
        event, provider.name, VOICE, end_map, T0, hold_planner=PLANNER
    )
    assert first and r["action"] == "deferred" and kinds(store) == ["pause"]
    after = T0 + timedelta(hours=2)
    done = store.replay_deferred_voice(provider.name, VOICE, end_map, after, hold_planner=PLANNER)
    assert done["counts"] == {"applied": 1}
    assert done["results"][0]["holds"][0]["action"] == "resume"
    again = store.apply_voice_webhook(
        event, provider.name, VOICE, end_map, after, hold_planner=PLANNER
    )
    assert again[0] is False
    assert kinds(store) == ["pause", "resume"]


def test_failed_hold_change_rolls_back_the_attempt_task_and_key(store, monkeypatch):
    provider, task_id = held_voice_task(store)
    client = client_for(store, provider)

    def boom(*args, **kwargs):
        raise RuntimeError("crash while ending holds")

    monkeypatch.setattr("calls.store.end_task_holds", boom)
    with pytest.raises(RuntimeError):
        client.post("/v1/calls/aircall/webhook", json=ended("answered"))
    assert store.load_engine().tasks[task_id].is_open
    assert store.voice_attempts()[0].call_id is None
    assert kinds(store) == ["pause"]
    monkeypatch.undo()
    assert post(client, ended("answered"))["holds"][0]["action"] == "resume"
