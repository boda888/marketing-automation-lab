"""A person resolves an `outcome_unknown` voice attempt: read route, resolve route, and the
compare-and-set that keeps a dispatch from writing over a status or resolution."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import pytest
from calls import CallStore, EngagementEvent, Lead
from calls.api import create_app
from calls.store import attempt_from_doc, attempt_to_doc
from calls.voice import (
    FakeVoiceProvider,
    ResolveConflict,
    VoiceAttempt,
    VoiceDispatcher,
    attempt_key,
    resolve_unknown,
)
from calls.voice_batch import dispatch_due
from fastapi.testclient import TestClient

T0 = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)  # Monday, 10:00 London
P1, P2 = "+442079460001", "+442079460002"
VOICE = "ai-voice"
TOKEN = "api-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOTE = "ops checked the vendor dashboard"


@pytest.fixture
def store(tmp_path):
    with CallStore(str(tmp_path / "calls.db")) as s:
        yield s


def seed(store: CallStore, *leads: Lead) -> dict[str, str]:
    out = {}
    with store.engine() as eng:
        for i, lead in enumerate(leads):
            ev = EngagementEvent(
                "instantly", f"r-{lead.lead_id}", lead.lead_id, "reply",
                T0 + timedelta(minutes=i), reply_class="interested",
            )  # fmt: skip
            out[lead.lead_id] = eng.ingest(ev, lead).task.task_id
    return out


def disp(provider) -> VoiceDispatcher:
    return VoiceDispatcher(provider, "agent-1")


def unknown_attempt(store: CallStore, provider: FakeVoiceProvider) -> str:
    """One voice task whose create timed out -> the ledger key of its outcome_unknown row."""
    seed(store, Lead("l1", P1, VOICE))
    rep = dispatch_due(store, disp(provider), VOICE, T0)
    assert rep["counts"] == {"outcome_unknown": 1}
    return rep["decisions"][0]["attempt"]["idempotency_key"]


def lost() -> FakeVoiceProvider:
    """No native key, no lookup; the first create times out before anything was placed."""
    return FakeVoiceProvider(native_idempotency=False, script=["unknown_lost"])


def attempt(**kw) -> VoiceAttempt:
    base = VoiceAttempt("vc_1", "t1", "l1", "fake", P1, "outcome_unknown", T0, T0, T0)
    return replace(base, **kw)


# -- the rule ------------------------------------------------------------------------
def test_not_placed_marks_the_attempt_for_a_resend_and_keeps_it_unknown():
    a = resolve_unknown(attempt(), "not_placed", T0, NOTE)
    assert (a.state, a.confirmed_absent) == ("outcome_unknown", True)
    assert a.detail == f"not placed (checked by a person): {NOTE}"


def test_adopt_takes_the_call_id_and_maps_the_status():
    a = resolve_unknown(attempt(), "adopt", T0, NOTE, call_id=" call_9 ", provider_status="ENDED")
    assert (a.state, a.provider_call_id, a.provider_status) == ("completed", "call_9", "ENDED")
    assert resolve_unknown(attempt(), "adopt", T0, NOTE, call_id="c").state == "queued"


@pytest.mark.parametrize(
    ("kw", "err"),
    [
        ({"resolution": "adopt"}, "call_id"),
        ({"resolution": "adopt", "call_id": "c", "provider_status": "ringing?"}, "unmapped"),
        ({"resolution": "not_placed", "call_id": "c"}, "no call_id"),
        ({"resolution": "redial"}, "resolution must be"),
        ({"resolution": "not_placed", "note": "  "}, "note required"),
        ({"resolution": "not_placed", "at": datetime(2026, 12, 7, 10)}, "timezone"),
    ],
)
def test_requests_that_make_no_sense_are_refused(kw, err):
    args = {"at": T0, "note": NOTE, **kw}
    with pytest.raises(ValueError, match=err):
        resolve_unknown(attempt(), **args)


def test_an_attempt_with_an_answer_cannot_be_resolved():
    with pytest.raises(ResolveConflict):
        resolve_unknown(attempt(state="queued"), "not_placed", T0, NOTE)


def test_rows_written_before_the_flag_existed_read_as_not_confirmed():
    doc = json.loads(attempt_to_doc(attempt()))
    assert "confirmed_absent" not in doc  # unchanged docs for rows that never had it
    assert attempt_from_doc(json.dumps(doc)).confirmed_absent is False
    flagged = attempt_to_doc(attempt(confirmed_absent=True))
    assert attempt_from_doc(flagged).confirmed_absent is True


# -- through the store and the tick ---------------------------------------------------
def test_not_placed_lets_the_next_tick_resend_once_without_a_lookup(store):
    provider = FakeVoiceProvider(native_idempotency=False, script=["unknown_lost"])
    key = unknown_attempt(store, provider)
    held = dispatch_due(store, disp(provider), VOICE, T0 + timedelta(minutes=5))
    assert held["counts"] == {"needs_review": 1} and provider.placed == {}

    store.resolve_voice_attempt(key, "not_placed", T0 + timedelta(minutes=6), NOTE)
    again = dispatch_due(store, disp(provider), VOICE, T0 + timedelta(minutes=10))
    assert again["counts"] == {"created": 1} and provider.placed == {P1: 1}
    row = store.voice_attempts()[0]
    assert (row.state, row.sends, row.confirmed_absent) == ("queued", 2, False)


def test_the_confirmation_is_spent_by_one_send(store):
    """A second timeout after the re-send needs a person again, not a third blind send."""
    provider = FakeVoiceProvider(native_idempotency=False, script=["unknown_lost", "unknown_sent"])
    key = unknown_attempt(store, provider)
    store.resolve_voice_attempt(key, "not_placed", T0 + timedelta(minutes=1), NOTE)
    resent = dispatch_due(store, disp(provider), VOICE, T0 + timedelta(minutes=5))
    assert resent["counts"] == {"outcome_unknown": 1}
    later = dispatch_due(store, disp(provider), VOICE, T0 + timedelta(minutes=10))
    assert later["counts"] == {"needs_review": 1} and provider.placed == {P1: 1}


def test_adopt_stops_the_redial_and_waits_for_the_outcome(store):
    provider = FakeVoiceProvider(native_idempotency=False, script=["unknown_sent"])
    key = unknown_attempt(store, provider)
    a = store.resolve_voice_attempt(
        key, "adopt", T0 + timedelta(minutes=3), NOTE, call_id="call_1", provider_status="COMPLETED"
    )
    assert a.state == "completed"
    rep = dispatch_due(store, disp(provider), VOICE, T0 + timedelta(minutes=10))
    assert (rep["waiting"], rep["decisions"], rep["ok"]) == (1, [], True)
    assert provider.placed == {P1: 1}


def test_unknown_key_and_double_resolution(store):
    key = unknown_attempt(store, lost())
    with pytest.raises(KeyError):
        store.resolve_voice_attempt("vc_nope", "not_placed", T0, NOTE)
    store.resolve_voice_attempt(key, "adopt", T0, NOTE, call_id="c1")
    with pytest.raises(ResolveConflict):
        store.resolve_voice_attempt(key, "not_placed", T0, NOTE)


@dataclass
class ResolvesWhileSending(FakeVoiceProvider):
    """A person tries to resolve the attempt while its create request is in the air."""

    store: CallStore | None = None
    seen: list[str] | None = None

    def create_call(self, request):
        try:
            self.store.resolve_voice_attempt(
                request.idempotency_key, "not_placed", T0 + timedelta(seconds=5), NOTE
            )
            self.seen.append("resolved")
        except ResolveConflict:
            self.seen.append("conflict")
        return super().create_call(request)


def test_no_resolution_while_a_send_is_claimed(store):
    seed(store, Lead("l1", P1, VOICE))
    seen: list[str] = []
    provider = ResolvesWhileSending(store=store, seen=seen)
    rep = dispatch_due(store, disp(provider), VOICE, T0)
    assert seen == ["conflict"] and rep["counts"] == {"created": 1}


@dataclass
class ChangedDuringLookup(FakeVoiceProvider):
    """Between the dispatch's read of the row and its claim, another writer changes it."""

    store: CallStore | None = None
    change: str = "adopt"

    def lookup(self, idempotency_key):
        at = T0 + timedelta(minutes=4)
        if self.change == "adopt":
            self.store.resolve_voice_attempt(idempotency_key, "adopt", at, NOTE, call_id="c7")
        else:
            self.store.record_voice_status(idempotency_key, "COMPLETED", at, call_id="c7")
        return None  # the provider's search has not caught up yet


@pytest.mark.parametrize("change", ["adopt", "webhook"])
def test_a_write_after_the_dispatch_read_the_row_wins_over_its_send(store, change):
    provider = ChangedDuringLookup(
        native_idempotency=False, can_lookup=True, script=["unknown_lost"], store=store
    )
    provider.change = change
    unknown_attempt(store, provider)
    rep = dispatch_due(store, disp(provider), VOICE, T0 + timedelta(minutes=5))
    assert [d["action"] for d in rep["decisions"]] == ["in_flight"]
    assert provider.placed == {}  # nothing was sent over the person's / webhook's answer
    row = store.voice_attempts()[0]
    assert (row.provider_call_id, row.sends) == ("c7", 1)
    assert row.state in ("queued", "completed")


# -- routes --------------------------------------------------------------------------
def client_for(store) -> TestClient:
    voice = disp(FakeVoiceProvider(native_idempotency=False))
    return TestClient(create_app(store, TOKEN, voice=voice, voice_rep=VOICE))


def test_read_route_lists_attempts_by_state(store):
    provider = FakeVoiceProvider(native_idempotency=False, script=["unknown_lost"])
    key = unknown_attempt(store, provider)
    seed(store, Lead("l2", P2, VOICE))
    dispatch_due(store, disp(provider), VOICE, T0 + timedelta(minutes=1))  # l2 -> queued
    client = client_for(store)
    assert client.get("/v1/calls/voice/attempts").status_code == 401
    r = client.get("/v1/calls/voice/attempts", params={"state": "outcome_unknown"}, headers=AUTH)
    body = r.json()
    assert r.status_code == 200 and body["count"] == 1
    row = body["attempts"][0]
    assert (row["idempotency_key"], row["lead_id"], row["claimed"]) == (key, "l1", False)
    everything = client.get("/v1/calls/voice/attempts", params={"limit": 1}, headers=AUTH).json()
    assert everything["count"] == 2 and len(everything["attempts"]) == 1
    bad = client.get("/v1/calls/voice/attempts", params={"state": "lost"}, headers=AUTH)
    assert bad.status_code == 422


def test_resolve_route_status_codes(store):
    key = unknown_attempt(store, lost())
    client = client_for(store)
    url = f"/v1/calls/voice/attempts/{key}/resolve"
    ok = {"resolution": "not_placed", "note": NOTE}
    assert client.post(url, json=ok).status_code == 401
    assert client.post(url, json={**ok, "resolution": "redial"}, headers=AUTH).status_code == 422
    adopt_no_id = {"resolution": "adopt", "note": NOTE}
    assert client.post(url, json=adopt_no_id, headers=AUTH).status_code == 422
    assert client.post(url, json={**ok, "note": ""}, headers=AUTH).status_code == 422
    missing = client.post("/v1/calls/voice/attempts/vc_nope/resolve", json=ok, headers=AUTH)
    assert missing.status_code == 404
    r = client.post(url, json={"resolution": "adopt", "note": NOTE, "call_id": "c1"}, headers=AUTH)
    assert r.status_code == 200 and r.json()["state"] == "queued"
    assert r.json()["provider_call_id"] == "c1"
    assert client.post(url, json=ok, headers=AUTH).status_code == 409  # already answered


def test_attempt_key_is_the_ledger_key(store):
    ids = seed(store, Lead("l1", P1, VOICE))
    dispatch_due(store, disp(FakeVoiceProvider()), VOICE, T0)
    task = store.load_engine().tasks[ids["l1"]]
    assert store.voice_attempts()[0].idempotency_key == attempt_key(task)
