"""Consent records in the store, read by the AI-voice tick, and the consent routes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from calls import CallStore, EngagementEvent, Lead
from calls.api import consent_policy_from_env, create_app
from calls.consent import ConsentConflict, ConsentPolicy, ConsentRecord
from calls.voice import FakeVoiceProvider, VoiceDispatcher
from calls.voice_batch import dispatch_due
from fastapi.testclient import TestClient

T0 = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)  # Monday, 10:00 London
P1, P2 = "+442079460001", "+442079460002"
VOICE = "ai-voice"
TOKEN = "api-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def store(tmp_path):
    with CallStore(str(tmp_path / "calls.db")) as s:
        yield s


def seed(store: CallStore, *leads: Lead) -> None:
    with store.engine() as eng:
        for i, lead in enumerate(leads):
            ev = EngagementEvent(
                "instantly", f"r-{lead.lead_id}", lead.lead_id, "reply",
                T0 + timedelta(minutes=i), reply_class="interested",
            )  # fmt: skip
            eng.ingest(ev, lead)


def rec(lead_id: str, phone: str, **kw) -> ConsentRecord:
    base = {
        "basis": "express_written",
        "evidence": f"form sub_{lead_id} on demo.example/book",
        "captured_at": T0 - timedelta(days=2),
        "source": "web_form",
    }
    base.update(kw)
    return ConsentRecord(lead_id, phone, **base)


def test_records_survive_a_reopen_and_merge_rules_hold(tmp_path):
    path = str(tmp_path / "c.db")
    with CallStore(path) as s:
        assert s.put_consent(rec("l1", P1)) == (rec("l1", P1), True)
        assert s.put_consent(rec("l1", P1))[1] is False  # same record re-sent
        assert s.withdraw_consent("nobody", T0, "x") is None
        gone, changed = s.withdraw_consent("l1", T0 - timedelta(hours=1), "said stop")
        assert changed and gone.withdrawn
        assert s.withdraw_consent("l1", T0, "again")[1] is False
    with CallStore(path) as s:
        stored = s.consent_for("l1")
        assert stored == gone and stored.withdrawal_evidence == "said stop"
        with pytest.raises(ConsentConflict):
            s.put_consent(rec("l1", P1))  # old opt-in re-imported
        assert s.consent_for("l1") == gone
        fresh = rec("l1", P1, captured_at=T0 - timedelta(minutes=5), evidence="form sub_99")
        assert s.put_consent(fresh)[0] == fresh


def test_tick_holds_leads_without_consent_and_rings_the_rest(store):
    seed(store, Lead("l1", P1, VOICE), Lead("l2", P2, VOICE))
    store.put_consent(rec("l2", P2))
    provider = FakeVoiceProvider()
    d = VoiceDispatcher(provider, "agent-1", consent_policy=ConsentPolicy())
    report = dispatch_due(store, d, VOICE, T0 + timedelta(minutes=5))
    by_lead = {x["lead_id"]: (x["action"], x["reason"]) for x in report["decisions"]}
    assert by_lead["l1"] == ("held", "consent_missing")
    assert by_lead["l2"][0] == "created"
    assert provider.placed == {P2: 1}
    assert store.voice_attempts() and all(a.lead_id == "l2" for a in store.voice_attempts())
    assert d.consent("l2") is None  # the store lookup is not left on the dispatcher


def test_withdrawal_landing_mid_tick_holds_the_next_create(store):
    seed(store, Lead("l1", P1, VOICE), Lead("l2", P2, VOICE))
    store.put_consent(rec("l1", P1))
    store.put_consent(rec("l2", P2))

    class WithdrawsL2(FakeVoiceProvider):
        def create_call(self, request):
            result = super().create_call(request)
            store.withdraw_consent("l2", T0, "replied: no AI calls")  # lands mid-tick
            return result

    provider = WithdrawsL2()
    d = VoiceDispatcher(provider, "agent-1", consent_policy=ConsentPolicy())
    report = dispatch_due(store, d, VOICE, T0 + timedelta(minutes=5))
    assert [(x["lead_id"], x["action"]) for x in report["decisions"]] == [
        ("l1", "created"),
        ("l2", "skipped"),
    ]
    assert provider.placed == {P1: 1}


def test_consent_routes(store):
    client = TestClient(create_app(store, api_token=TOKEN))
    body = {
        "phone": "+44 20 7946 0001",
        "basis": "express_written",
        "evidence": "form sub_1",
        "captured_at": (T0 - timedelta(days=1)).isoformat(),
        "source": "web_form",
    }
    assert client.put("/v1/calls/consent/l1", json=body).status_code == 401
    assert client.get("/v1/calls/consent/l1", headers=AUTH).status_code == 404
    r = client.put("/v1/calls/consent/l1", json=body, headers=AUTH)
    assert r.status_code == 200 and r.json()["changed"] is True
    assert r.json()["consent"]["phone"] == P1  # normalised to E.164
    assert client.put("/v1/calls/consent/l1", json=body, headers=AUTH).json()["changed"] is False
    bad = [
        {**body, "phone": "n/a"},
        {**body, "basis": "implied"},
        {**body, "captured_at": "2026-12-06T10:00:00"},
        {**body, "evidence": ""},
    ]
    for b in bad:
        assert client.put("/v1/calls/consent/l1", json=b, headers=AUTH).status_code == 422
    older = {**body, "captured_at": (T0 - timedelta(days=9)).isoformat()}
    assert client.put("/v1/calls/consent/l1", json=older, headers=AUTH).status_code == 409
    w = client.post(
        "/v1/calls/consent/l1/withdraw",
        json={"evidence": "asked on call", "at": T0.isoformat()},
        headers=AUTH,
    )
    assert w.status_code == 200 and w.json()["consent"]["withdrawn_at"] == T0.isoformat()
    assert client.put("/v1/calls/consent/l1", json=body, headers=AUTH).status_code == 409
    got = client.get("/v1/calls/consent/l1", headers=AUTH).json()["consent"]
    assert got["withdrawal_evidence"] == "asked on call"
    missing = client.post("/v1/calls/consent/l9/withdraw", json={"evidence": "x"}, headers=AUTH)
    assert missing.status_code == 404


def test_policy_from_env_is_always_on_and_validated():
    assert consent_policy_from_env({}) == ConsentPolicy()
    policy = consent_policy_from_env(
        {
            "CALLS_VOICE_CONSENT_BASES": "express_written, legitimate_interest",
            "CALLS_VOICE_CONSENT_MAX_AGE_DAYS": "365",
        }
    )
    assert policy.allowed_bases == {"express_written", "legitimate_interest"}
    assert policy.max_age == timedelta(days=365)
    for env in (
        {"CALLS_VOICE_CONSENT_BASES": "implied"},
        {"CALLS_VOICE_CONSENT_MAX_AGE_DAYS": "0"},
        {"CALLS_VOICE_CONSENT_MAX_AGE_DAYS": "a year"},
        {"CALLS_VOICE_CONSENT_MAX_AGE_DAYS": "inf"},
    ):
        with pytest.raises(RuntimeError, match="consent policy"):
            consent_policy_from_env(env)
