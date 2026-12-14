"""AI-voice tick: the voice rep's CALL tasks -> dispatch_voice, plus the route over it."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from aircall_server import FakeAircallServer
from calls import CallStore, EngagementEvent, Lead
from calls.api import app_from_env, create_app
from calls.cli import ConfigError, SyncConfig, config_from_env
from calls.voice import FakeVoiceProvider, VoiceCallRequest, VoiceDispatcher, attempt_key
from calls.voice_batch import dispatch_due
from fastapi.testclient import TestClient

T0 = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)  # Monday, 10:00 London
P1, P2, P3 = "+442079460001", "+442079460002", "+442079460003"
VOICE = "ai-voice"
TOKEN = "api-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def seed(store: CallStore, *leads: Lead, at: datetime = T0) -> dict[str, str]:
    """One interested reply per lead -> one CALL task each; returns lead id -> task id."""
    out = {}
    with store.engine() as eng:
        for i, lead in enumerate(leads):
            ev = EngagementEvent(
                "instantly", f"r-{lead.lead_id}", lead.lead_id, "reply",
                at + timedelta(minutes=i), reply_class="interested",
            )  # fmt: skip
            out[lead.lead_id] = eng.ingest(ev, lead).task.task_id
    return out


@pytest.fixture
def store(tmp_path):
    with CallStore(str(tmp_path / "calls.db")) as s:
        yield s


def disp(provider, **kw) -> VoiceDispatcher:
    return VoiceDispatcher(provider, "agent-1", **kw)


def test_only_the_voice_reps_call_tasks_are_dispatched(store):
    ids = seed(store, Lead("l1", P1, VOICE), Lead("l2", P2, "rep-a"), Lead("l3", P3, VOICE))
    provider = FakeVoiceProvider()
    rep = dispatch_due(store, disp(provider), VOICE, T0)
    assert [d["task_id"] for d in rep["decisions"]] == [ids["l1"], ids["l3"]]  # oldest first
    assert rep["counts"] == {"created": 2} and rep["ok"] is True
    assert provider.placed == {P1: 1, P3: 1}  # the human rep's lead is not rung
    assert rep["decisions"][0]["attempt"]["state"] == "queued"


def test_second_tick_waits_on_answered_attempts_without_using_the_limit(store):
    seed(store, Lead("l1", P1, VOICE), Lead("l2", P2, VOICE))
    provider = FakeVoiceProvider()
    first = dispatch_due(store, disp(provider), VOICE, T0, limit=1)
    assert first["counts"] == {"created": 1} and first["remaining"] == 1
    second = dispatch_due(store, disp(provider), VOICE, T0 + timedelta(minutes=5), limit=1)
    assert second["waiting"] == 1 and second["counts"] == {"created": 1}
    third = dispatch_due(store, disp(provider), VOICE, T0 + timedelta(minutes=10))
    assert (third["waiting"], third["decisions"], third["remaining"]) == (2, [], 0)
    assert provider.placed == {P1: 1, P2: 1}


@dataclass
class StopsOtherLead(FakeVoiceProvider):
    """While l1's call is being created, l2 unsubscribes (written by another process)."""

    store: CallStore | None = None

    def create_call(self, request: VoiceCallRequest):
        if self.store is not None and request.lead_id == "l1":
            ev = EngagementEvent("instantly", "u-l2", "l2", "unsubscribe", T0)
            with self.store.engine() as eng:
                eng.ingest(ev, Lead("l2", P2, VOICE))
        return super().create_call(request)


def test_a_stop_that_lands_mid_tick_prevents_the_next_create(store):
    seed(store, Lead("l1", P1, VOICE), Lead("l2", P2, VOICE))
    provider = StopsOtherLead(store=store)
    rep = dispatch_due(store, disp(provider), VOICE, T0)
    assert [d["action"] for d in rep["decisions"]] == ["created", "skipped"]
    assert rep["decisions"][1]["reason"].startswith("changed during tick")
    assert provider.placed == {P1: 1}


def test_a_lead_stopped_without_closing_its_task_is_gated_by_the_live_stop_state(store):
    ids = seed(store, Lead("l1", P1, VOICE))
    with store.engine() as eng:  # e.g. a stop recorded by another path; task still CALL
        eng._stopped["l1"] = "meeting booked"
    d = disp(FakeVoiceProvider())
    rep = dispatch_due(store, d, VOICE, T0)
    assert rep["decisions"][0] == {
        "task_id": ids["l1"], "lead_id": "l1", "action": "skipped",
        "reason": "lead stopped: meeting booked", "attempt": None,
    }  # fmt: skip
    assert d.stop_reason("l1") is None  # the dispatcher's own hook is put back


class Boom(FakeVoiceProvider):
    def create_call(self, request: VoiceCallRequest):
        raise RuntimeError("provider bug")


def test_a_provider_exception_stops_the_tick_and_leaves_the_claim_as_outcome_unknown(store):
    ids = seed(store, Lead("l1", P1, VOICE), Lead("l2", P2, VOICE))
    rep = dispatch_due(store, disp(Boom()), VOICE, T0)
    assert [d["action"] for d in rep["decisions"]] == ["error"]
    assert rep["stopped"] == "RuntimeError: provider bug" and rep["remaining"] == 1
    assert rep["ok"] is False
    assert rep["outcome_unknown"]["count"] == 1
    assert rep["outcome_unknown"]["attempts"][0]["task_id"] == ids["l1"]


def test_outcome_unknown_without_native_key_or_lookup_goes_to_review_not_redial(store):
    seed(store, Lead("l1", P1, VOICE))
    provider = FakeVoiceProvider(native_idempotency=False, script=["unknown_sent"])
    first = dispatch_due(store, disp(provider), VOICE, T0)
    assert first["counts"] == {"outcome_unknown": 1} and first["ok"] is False
    later = dispatch_due(store, disp(provider), VOICE, T0 + timedelta(minutes=5))
    assert later["counts"] == {"needs_review": 1} and later["outcome_unknown"]["count"] == 1
    assert provider.placed == {P1: 1}


def test_a_due_callback_is_released_and_dispatched_with_a_new_key(store):
    ids = seed(store, Lead("l1", P1, VOICE))
    provider = FakeVoiceProvider()
    dispatch_due(store, disp(provider), VOICE, T0)
    with store.engine() as eng:
        eng.tasks[ids["l1"]].attempts += 1  # the agent's call ended in no answer
        eng.schedule_callback(ids["l1"], T0 + timedelta(hours=1), T0 + timedelta(hours=2))
    rep = dispatch_due(store, disp(provider), VOICE, T0 + timedelta(hours=2))
    assert rep["released"] == [ids["l1"]] and rep["counts"] == {"created": 1}
    assert len({r.idempotency_key for r in provider.requests}) == 2


def test_contexts_reach_the_provider_per_lead(store):
    seed(store, Lead("l1", P1, VOICE), Lead("l2", P2, VOICE))
    provider = FakeVoiceProvider()
    dispatch_due(store, disp(provider), VOICE, T0, contexts={"l1": {"first_name": "Ada"}})
    assert [dict(r.context) for r in provider.requests] == [{"first_name": "Ada"}, {}]


def test_arguments_are_checked(store):
    with pytest.raises(ValueError):
        dispatch_due(store, disp(FakeVoiceProvider()), VOICE, T0.replace(tzinfo=None))
    with pytest.raises(ValueError):
        dispatch_due(store, disp(FakeVoiceProvider()), "", T0)
    with pytest.raises(ValueError):
        dispatch_due(store, disp(FakeVoiceProvider()), VOICE, T0, limit=0)


# -- route ---------------------------------------------------------------------------
def test_route_runs_the_tick_behind_the_bearer_token(store):
    seed(store, Lead("l1", P1, VOICE))
    provider = FakeVoiceProvider()
    client = TestClient(create_app(store, TOKEN, voice=disp(provider), voice_rep=VOICE))
    body = {"as_of": T0.isoformat(), "contexts": {"l1": {"first_name": "Ada"}}}
    assert client.post("/v1/calls/voice/dispatch", json=body).status_code == 401
    r = client.post("/v1/calls/voice/dispatch", json=body, headers=AUTH)
    assert r.status_code == 200 and r.json()["counts"] == {"created": 1}
    assert provider.requests[0].context == {"first_name": "Ada"}
    naive = client.post("/v1/calls/voice/dispatch", json={"as_of": "2026-12-07T10:00:00"},
                        headers=AUTH)  # fmt: skip
    assert naive.status_code == 422
    too_many = client.post("/v1/calls/voice/dispatch", json={"limit": 501}, headers=AUTH)
    assert too_many.status_code == 422


def test_route_without_voice_config_is_503(store):
    client = TestClient(create_app(store, TOKEN))
    assert client.post("/v1/calls/voice/dispatch", headers=AUTH).status_code == 503


def test_app_refuses_half_a_voice_config_and_a_voice_rep_with_a_dialer_queue(tmp_path, store):
    with pytest.raises(ValueError, match="both"):
        create_app(store, TOKEN, voice=disp(FakeVoiceProvider()))
    with pytest.raises(ValueError, match="both"):
        create_app(store, TOKEN, voice_rep=VOICE)
    cfg = SyncConfig(str(tmp_path / "calls.db"), "Bearer x", {"rep-a": 1, VOICE: 2})
    with pytest.raises(ValueError, match="user id"):
        create_app(store, TOKEN, sync=cfg, voice=disp(FakeVoiceProvider()), voice_rep=VOICE)


def test_queue_sync_skips_the_voice_rep_and_stays_ok(tmp_path):
    """The two ticks side by side: the human rep's lead is queued, the voice rep's lead is
    rung by the agent and never put in a dialer queue, and the sync does not report the
    voice rep as an unread queue."""
    with FakeAircallServer() as srv, CallStore(str(tmp_path / "calls.db")) as store:
        seed(store, Lead("l1", P1, "rep-a"), Lead("l2", P2, VOICE))
        cfg = SyncConfig(store.path, "Bearer oauth", {"rep-a": 101}, 5, srv.base_url)
        provider = FakeVoiceProvider()
        client = TestClient(
            create_app(store, TOKEN, sync=cfg, voice=disp(provider), voice_rep=VOICE)
        )
        sync = client.post("/v1/calls/queue/sync", json={"as_of": T0.isoformat()}, headers=AUTH)
        assert sync.status_code == 200, sync.text
        assert sync.json()["ok"] is True and sync.json()["unread"] == {}
        assert srv.numbers(101) == [P1]
        voice = client.post("/v1/calls/voice/dispatch", json={"as_of": T0.isoformat()},
                            headers=AUTH)  # fmt: skip
        assert voice.json()["counts"] == {"created": 1} and provider.placed == {P2: 1}


def test_task_moved_from_a_human_rep_to_the_voice_rep_leaves_the_queue(tmp_path):
    with FakeAircallServer() as srv, CallStore(str(tmp_path / "calls.db")) as store:
        ids = seed(store, Lead("l1", P1, "rep-a"))
        cfg = SyncConfig(store.path, "Bearer oauth", {"rep-a": 101}, 5, srv.base_url)
        client = TestClient(
            create_app(store, TOKEN, sync=cfg, voice=disp(FakeVoiceProvider()), voice_rep=VOICE)
        )
        client.post("/v1/calls/queue/sync", json={"as_of": T0.isoformat()}, headers=AUTH)
        assert srv.numbers(101) == [P1]
        at = (T0 + timedelta(minutes=5)).isoformat()
        r = client.post(
            f"/v1/calls/tasks/{ids['l1']}/reassign", json={"rep_id": VOICE, "at": at}, headers=AUTH
        )
        assert r.status_code == 200
        again = client.post("/v1/calls/queue/sync", json={"as_of": at}, headers=AUTH).json()
        assert srv.numbers(101) == [] and again["ok"] is True


def test_env_config_for_voice(monkeypatch, tmp_path):
    env = {
        "CALLS_API_TOKEN": TOKEN,
        "CALLS_DB_PATH": str(tmp_path / "env.db"),
        "CALLS_VOICE_AGENT_ID": "agent-1",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(RuntimeError, match="CALLS_VOICE_REP"):
        app_from_env()
    monkeypatch.setenv("CALLS_VOICE_REP", VOICE)
    with pytest.raises(RuntimeError, match="credentials"):
        app_from_env()
    monkeypatch.setenv("CALLS_AIRCALL_ACCESS_TOKEN", "oauth")
    monkeypatch.setenv("CALLS_AIRCALL_USER_MAP", '{"rep-a": 101}')
    app = TestClient(app_from_env())
    assert app.get("/healthz").status_code == 200
    monkeypatch.setenv("CALLS_AIRCALL_USER_MAP", '{"rep-a": 101, "ai-voice": 102}')
    with pytest.raises(ConfigError, match="CALLS_VOICE_REP"):
        config_from_env(dict(os.environ))


def test_keys_in_the_report_match_the_ledger(store):
    ids = seed(store, Lead("l1", P1, VOICE))
    rep = dispatch_due(store, disp(FakeVoiceProvider()), VOICE, T0)
    task = store.load_engine().tasks[ids["l1"]]
    assert rep["decisions"][0]["attempt"]["idempotency_key"] == attempt_key(task)
