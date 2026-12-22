"""Aircall `ai_voice_agent.started` / `.ended` webhooks joined back to the voice attempt
and its task: parse, match, outcome map, dedupe, claim, and the shared webhook route."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from calls import CallStore, EngagementEvent, Lead
from calls.api import create_app
from calls.dispositions import PayloadError, TagMap
from calls.store import event_from_doc, event_to_doc
from calls.voice import FakeVoiceProvider, VoiceAttempt, VoiceDispatcher
from calls.voice_batch import dispatch_due
from calls.voice_intake import EndReasonMap, VoiceCallEvent, match_attempt, parse_ai_voice
from fastapi.testclient import TestClient

T0 = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
P1, P2 = "+442079460001", "+442079460002"
VOICE = "ai-voice"
AGENT = "agent-1"
TOKEN = "api-token-0123456789"
HOOK = "hook-token-abcdef"
AUTH_H = {"Authorization": f"Bearer {TOKEN}"}
CALL = 9001
END_MAP = {"answered": "connected", "disconnected": "callback", "caller_hung_up": "no_answer"}


def unix(at: datetime) -> int:
    return int(at.timestamp())


def ai(
    event: str,
    *,
    call_id: int = CALL,
    number: str | None = P1,
    agent: str = AGENT,
    started: datetime = T0 + timedelta(minutes=1),
    ended: datetime | None = None,
    reason: str | None = None,
    token: str = HOOK,
) -> dict:
    data: dict = {
        "id": call_id,
        "call_id": call_id,
        "call_uuid": f"uuid-{call_id}",
        "ai_voice_agent_id": agent,
        "ai_voice_agent_name": "Qualifier",
        "ai_voice_agent_session_id": "sess-1",
        "number_id": 42,
        "aircall_number": "+442079460999",
        "created_at": unix(started) - 5,
        "started_at": unix(started),
    }
    if number is not None:
        data["external_caller_number"] = number
    if event == "ai_voice_agent.ended":
        data["ended_at"] = unix(ended or started + timedelta(minutes=2))
        data["call_end_reason"] = reason
    return {"event": event, "token": token, "timestamp": unix(started), "data": data}


@pytest.fixture
def store(tmp_path):
    with CallStore(str(tmp_path / "calls.db")) as s:
        yield s


def seed(store: CallStore, lead: Lead, at: datetime = T0) -> str:
    with store.engine() as eng:
        ev = EngagementEvent(
            "instantly", f"r-{lead.lead_id}", lead.lead_id, "reply", at, reply_class="interested"
        )
        return eng.ingest(ev, lead).task.task_id


def app(store, provider, end_map=END_MAP, **kw) -> TestClient:
    voice = VoiceDispatcher(provider, AGENT)
    ends = EndReasonMap(end_map, timedelta(hours=24)) if end_map is not None else None
    return TestClient(
        create_app(
            store, TOKEN, aircall_token=HOOK, voice=voice, voice_rep=VOICE, end_reasons=ends, **kw
        )
    )


def queued(store, provider, phone=P1, at=T0) -> str:
    seed(store, Lead("l1", phone, VOICE), at)
    rep = dispatch_due(store, VoiceDispatcher(provider, AGENT), VOICE, at)
    assert rep["counts"] == {"created": 1}
    return rep["decisions"][0]["attempt"]["idempotency_key"]


def post(client, payload):
    return client.post("/v1/calls/aircall/webhook", json=payload)


# -- parse --------------------------------------------------------------------------------
def test_parse_started_and_ended():
    s = parse_ai_voice(ai("ai_voice_agent.started", number="+44 20 7946 0001"))
    assert (s.event, s.call_id, s.agent_id, s.number) == ("started", "9001", AGENT, P1)
    assert s.at == s.started_at == T0 + timedelta(minutes=1)
    assert s.key == "aircall_ai:9001:started"
    e = parse_ai_voice(ai("ai_voice_agent.ended", reason=" answered "))
    assert e.end_reason == "answered" and e.at == T0 + timedelta(minutes=3)


def test_parse_ignores_other_events_and_refuses_bad_payloads():
    assert parse_ai_voice({"event": "ai_voice_agent.other"}) is None
    assert parse_ai_voice({"event": "call.ended"}) is None
    bad = ai("ai_voice_agent.started")
    bad["data"]["call_id"] = "9001"
    with pytest.raises(PayloadError):
        parse_ai_voice(bad)
    no_end = ai("ai_voice_agent.ended")
    del no_end["data"]["ended_at"]
    with pytest.raises(PayloadError):
        parse_ai_voice(no_end)
    no_agent = ai("ai_voice_agent.started")
    no_agent["data"]["ai_voice_agent_id"] = " "
    with pytest.raises(PayloadError):
        parse_ai_voice(no_agent)
    assert parse_ai_voice(ai("ai_voice_agent.started", number="anonymous")).number is None


def test_end_reason_map_only_takes_known_reasons_and_outcomes():
    with pytest.raises(ValueError, match="unknown call_end_reason"):
        EndReasonMap({"voicemail": "voicemail"}, timedelta(hours=1))
    with pytest.raises(ValueError, match="unknown outcome"):
        EndReasonMap({"answered": "won"}, timedelta(hours=1))
    m = EndReasonMap({"Answered": "connected"}, timedelta(hours=1))
    assert isinstance(m, TagMap)
    assert m.outcome("ANSWERED") == "connected" and m.outcome(None) is None


# -- match ---------------------------------------------------------------------------------
def attempt(key, phone=P1, state="queued", call_id=None, created=T0):
    return VoiceAttempt(
        key, f"t-{key}", "l1", "fake", phone, state, created, created, created + timedelta(hours=1),
        call_id=call_id,
    )  # fmt: skip


def test_match_by_call_id_then_number_in_lifetime():
    ev = parse_ai_voice(ai("ai_voice_agent.started"))
    known = attempt("a", state="completed", call_id="9001")
    assert match_attempt(ev, [attempt("b"), known], "fake") == (known, "")
    one = attempt("b")
    assert match_attempt(ev, [one, attempt("c", phone=P2)], "fake") == (one, "")
    assert match_attempt(ev, [one, attempt("d")], "fake") == (None, "ambiguous")
    assert match_attempt(ev, [attempt("e", state="rejected")], "fake") == (None, "unmatched")
    assert match_attempt(ev, [one], "other_provider") == (None, "unmatched")
    late = attempt("f", created=T0 - timedelta(hours=2))  # expired 55 min before the call
    assert match_attempt(ev, [late], "fake") == (None, "unmatched")


# -- route ---------------------------------------------------------------------------------
def test_started_then_ended_completes_attempt_and_task(store):
    provider = FakeVoiceProvider()
    key = queued(store, provider)
    client = app(store, provider)
    r = post(client, ai("ai_voice_agent.started")).json()
    assert r["action"] == "recorded" and r["attempt_state"] == "in_progress"
    a = store.voice_attempts()[0]
    assert (a.call_id, a.state, a.provider_call_id) == ("9001", "in_progress", "call_1")
    r = post(client, ai("ai_voice_agent.ended", reason="answered")).json()
    assert r["action"] == "applied" and r["outcome"] == "connected"
    assert r["sequence_hint"] == "continue" and r["idempotency_key"] == key
    task = store.load_engine().tasks[r["task_id"]]
    assert (task.state, task.outcome) == ("done", "connected")
    a = store.voice_attempts()[0]
    assert (a.state, a.end_reason) == ("completed", "answered")
    again = post(client, ai("ai_voice_agent.ended", reason="answered")).json()
    assert again["duplicate"] is True and again["action"] == "applied"
    listed = client.get("/v1/calls/voice/attempts", headers={"Authorization": f"Bearer {TOKEN}"})
    assert listed.json()["attempts"][0]["end_reason"] == "answered"


def test_unmapped_reason_leaves_task_open_and_is_never_redialled(store):
    provider = FakeVoiceProvider()
    queued(store, provider)
    client = app(store, provider, end_map=None)
    r = post(client, ai("ai_voice_agent.ended", reason="escalated")).json()
    assert r["action"] == "needs_review" and r["reason"] == "unmapped call_end_reason"
    assert r["task_state"] == "call"
    rep = dispatch_due(store, VoiceDispatcher(provider, AGENT), VOICE, T0 + timedelta(hours=1))
    assert rep["waiting"] == 1 and rep["decisions"] == []
    assert provider.placed == {P1: 1}
    missing = post(client, ai("ai_voice_agent.ended", call_id=CALL + 1, reason=None)).json()
    assert missing["action"] == "unmatched"  # attempt already has call 9001; none open


def test_callback_reason_schedules_a_new_attempt(store):
    provider = FakeVoiceProvider()
    first = queued(store, provider)
    client = app(store, provider)
    r = post(client, ai("ai_voice_agent.ended", reason="disconnected")).json()
    assert r["action"] == "callback" and r["task_state"] == "callback"
    later = T0 + timedelta(days=1, minutes=5)
    rep = dispatch_due(store, VoiceDispatcher(provider, AGENT), VOICE, later)
    assert rep["released"] == [r["task_id"]] and rep["counts"] == {"created": 1}
    assert rep["decisions"][0]["attempt"]["idempotency_key"] != first
    assert provider.placed == {P1: 2}


def test_webhook_adopts_an_outcome_unknown_attempt(store):
    provider = FakeVoiceProvider(script=["unknown_sent"])
    seed(store, Lead("l1", P1, VOICE))
    rep = dispatch_due(store, VoiceDispatcher(provider, AGENT), VOICE, T0)
    assert rep["counts"] == {"outcome_unknown": 1}
    r = post(app(store, provider), ai("ai_voice_agent.started")).json()
    assert r["action"] == "recorded"
    a = store.voice_attempts()[0]
    assert a.state == "in_progress" and a.detail.startswith("adopted")


def test_out_of_order_started_after_ended_is_stale(store):
    provider = FakeVoiceProvider()
    queued(store, provider)
    client = app(store, provider)
    assert post(client, ai("ai_voice_agent.ended", reason="caller_hung_up")).json()["action"] == (
        "applied"
    )
    r = post(client, ai("ai_voice_agent.started")).json()
    assert r["action"] == "stale" and r["attempt_state"] == "completed"
    assert store.voice_attempts()[0].state == "completed"


def test_reassigned_task_is_left_to_a_person(store):
    provider = FakeVoiceProvider()
    queued(store, provider)
    with store.engine() as eng:
        task_id = next(iter(eng.tasks))
        eng.reassign(task_id, "rep-anna", T0 + timedelta(minutes=2))
    r = post(app(store, provider), ai("ai_voice_agent.ended", reason="answered")).json()
    assert r["action"] == "needs_review" and r["reason"] == "task no longer on the voice rep"
    assert store.load_engine().tasks[task_id].state == "call"


def test_ignored_unmatched_and_auth(store):
    provider = FakeVoiceProvider()
    queued(store, provider)
    client = app(store, provider)
    assert post(client, ai("ai_voice_agent.started", token="nope")).status_code == 401
    other = post(client, ai("ai_voice_agent.started", agent="inbound")).json()
    assert other == {"action": "ignored", "reason": "another AI voice agent"}
    other_event = post(client, {**ai("ai_voice_agent.started"), "event": "ai_voice_agent.x"})
    assert other_event.json()["action"] == "ignored"
    assert post(client, ai("ai_voice_agent.started", number=P2)).json()["action"] == "unmatched"
    bad = ai("ai_voice_agent.started")
    bad["data"]["created_at"] = "yesterday"
    assert post(client, bad).json()["action"] == "rejected"
    # no tag map: call.* events are ignored with a 200 (a 503 would count toward Aircall's
    # 50-failure webhook disable), AI-voice events do not need one
    r = post(client, {"event": "call.tagged", "token": HOOK, "data": {}})
    assert r.status_code == 200
    assert r.json()["action"] == "ignored" and "CALLS_AIRCALL_TAG_MAP" in r.json()["reason"]
    assert store.voice_attempts()[0].state == "queued"


def test_voice_not_configured_is_ignored(store):
    client = TestClient(
        create_app(store, TOKEN, aircall_token=HOOK, tag_map=TagMap({}, timedelta(1)))
    )
    r = post(client, ai("ai_voice_agent.started")).json()
    assert r == {"action": "ignored", "reason": "AI voice is not configured"}
    with pytest.raises(ValueError, match="end-reason map"):
        create_app(store, TOKEN, end_reasons=EndReasonMap({}, timedelta(hours=1)))


@dataclass
class WebhookDuringSend(FakeVoiceProvider):
    """Aircall answers the create, and its `started` webhook lands before the dispatch has
    committed that answer (the row is still claimed)."""

    client: TestClient | None = None
    statuses: list[int] | None = None

    def create_call(self, request):
        result = super().create_call(request)
        res = post(self.client, ai("ai_voice_agent.started", started=datetime.now(UTC)))
        self.statuses.append(res.status_code)
        return result


def test_webhook_during_a_claimed_send_is_deferred_then_redelivery_applies_it(store):
    now = datetime.now(UTC)
    provider = WebhookDuringSend(statuses=[])
    provider.client = app(store, provider)
    seed(store, Lead("l1", P1, VOICE), now)
    rep = dispatch_due(store, VoiceDispatcher(provider, AGENT), VOICE, now)
    assert rep["counts"] == {"created": 1}
    assert provider.statuses == [200]  # never a non-2xx toward Aircall's disable count
    assert store.voice_attempts()[0].state == "queued"  # dispatch's answer was not lost
    [(parked, _, tries)] = store.deferred_voice_events()
    assert (parked.key, tries) == ("aircall_ai:9001:started", 1)
    # Aircall redelivers anyway (at-least-once): processed, and the parked copy is dropped
    r = post(provider.client, ai("ai_voice_agent.started", started=now)).json()
    assert r["action"] == "recorded" and "duplicate" not in r
    assert store.voice_attempts()[0].call_id == "9001"
    assert store.deferred_voice_events() == []


def test_deferred_event_is_replayed_by_the_route_once_the_claim_ends(store):
    now = datetime.now(UTC)
    provider = WebhookDuringSend(statuses=[])
    client = provider.client = app(store, provider)
    seed(store, Lead("l1", P1, VOICE), now)
    dispatch_due(store, VoiceDispatcher(provider, AGENT), VOICE, now)
    assert provider.statuses == [200] and len(store.deferred_voice_events()) == 1
    r = client.post("/v1/calls/aircall/deferred/replay", headers=AUTH_H)
    assert r.status_code == 200
    body = r.json()
    assert body["counts"] == {"recorded": 1} and body["results"][0]["call_id"] == "9001"
    assert store.voice_attempts()[0].call_id == "9001"
    assert store.deferred_voice_events() == []
    # a late Aircall redelivery of the same event is a stored duplicate, nothing moves
    late = post(client, ai("ai_voice_agent.started", started=now)).json()
    assert late["duplicate"] is True
    again = client.post("/v1/calls/aircall/deferred/replay", headers=AUTH_H).json()
    assert again == {"counts": {}, "results": []}
    assert client.post("/v1/calls/aircall/deferred/replay").status_code == 401


def test_replay_keeps_an_event_while_the_claim_is_live_and_drops_a_processed_one(store):
    provider = FakeVoiceProvider()
    queued(store, provider)
    key = store.voice_attempts()[0].idempotency_key
    with store._write() as db:  # a dispatch is sending this attempt right now
        db.execute("UPDATE voice_attempts SET claim_until = ? WHERE idempotency_key = ?",
                   ((T0 + timedelta(hours=1)).timestamp(), key))  # fmt: skip
    event = parse_ai_voice(ai("ai_voice_agent.started"))
    first, r = store.apply_voice_webhook(event, provider.name, VOICE, None, T0)
    assert first and r["action"] == "deferred"
    store.apply_voice_webhook(event, provider.name, VOICE, None, T0)  # redelivered, still claimed
    assert [n for _, _, n in store.deferred_voice_events()] == [2]
    still = store.replay_deferred_voice(provider.name, VOICE, None, T0)
    assert still["counts"] == {"deferred": 1} and len(store.deferred_voice_events()) == 1
    # the event is processed by another path while parked (e.g. the route after the claim);
    # the replay then only drops the parked copy
    with store._write() as db:
        db.execute("INSERT INTO processed_keys (key, result) VALUES (?, ?)",
                   (event.key, '{"action": "recorded"}'))  # fmt: skip
    after = T0 + timedelta(hours=2)
    done = store.replay_deferred_voice(provider.name, VOICE, None, after)
    assert done["counts"] == {"duplicate": 1} and store.deferred_voice_events() == []


def test_event_doc_round_trip_keeps_answers_and_times():
    ended = parse_ai_voice(ai("ai_voice_agent.ended", reason="answered"))
    assert event_from_doc(event_to_doc(ended)) == ended
    summary = VoiceCallEvent(
        "summary", "9001", AGENT, None, T0, T0 + timedelta(minutes=4),
        answers={"book_meeting": "yes", "slots": ["mon", "tue"]},
    )  # fmt: skip
    assert event_from_doc(event_to_doc(summary)) == summary


def test_voice_dispatch_route_replays_what_its_own_tick_deferred(store):
    now = datetime.now(UTC)
    provider = WebhookDuringSend(statuses=[])
    client = provider.client = app(store, provider)
    seed(store, Lead("l1", P1, VOICE), now)
    r = client.post("/v1/calls/voice/dispatch", json={"as_of": now.isoformat()}, headers=AUTH_H)
    assert r.status_code == 200 and provider.statuses == [200]
    assert r.json()["counts"] == {"created": 1}
    assert r.json()["deferred_replay"] == {"recorded": 1}
    attempt = store.voice_attempts()[0]
    assert (attempt.state, attempt.call_id) == ("in_progress", "9001")
    assert store.deferred_voice_events() == []
    no_voice = TestClient(create_app(store, TOKEN, aircall_token=HOOK))
    assert no_voice.post("/v1/calls/aircall/deferred/replay", headers=AUTH_H).status_code == 503
