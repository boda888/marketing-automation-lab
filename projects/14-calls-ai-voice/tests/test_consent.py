"""Consent gate for AI-voice calls: record with evidence per lead + number, fail closed."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from calls import EngagementEvent, Lead, TaskEngine
from calls.consent import (
    ConsentConflict,
    ConsentPolicy,
    ConsentRecord,
    consent_block,
    merge_consent,
    withdraw,
)
from calls.voice import FakeVoiceProvider, VoiceDispatcher

NOW = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)  # Monday, 10:00 London
UK = "+442079460001"
OTHER = "+442079460002"
POLICY = ConsentPolicy()


def _record(**kw) -> ConsentRecord:
    base = {
        "lead_id": "lead-1",
        "phone": UK,
        "basis": "express_written",
        "evidence": "form sub_42 on demo.example/book",
        "captured_at": NOW - timedelta(days=3),
        "source": "web_form",
    }
    base.update(kw)
    return ConsentRecord(**base)


def test_block_reasons_in_order():
    assert consent_block(None, POLICY, UK, NOW) == ("held", "consent_missing")
    withdrawn = withdraw(_record(), NOW - timedelta(hours=1), "said stop on call c_9")
    assert consent_block(withdrawn, POLICY, UK, NOW) == ("skipped", "consent_withdrawn")
    assert consent_block(_record(), POLICY, OTHER, NOW) == ("held", "consent_other_number")
    li = _record(basis="legitimate_interest", evidence="LIA doc lia-2026-07")
    assert consent_block(li, POLICY, UK, NOW) == (
        "held",
        "consent_basis_not_allowed:legitimate_interest",
    )
    future = _record(captured_at=NOW + timedelta(minutes=5))
    assert consent_block(future, POLICY, UK, NOW) == ("held", "consent_in_future")
    assert consent_block(_record(), POLICY, UK, NOW) is None


def test_policy_bases_and_max_age():
    bases = frozenset({"express_written", "legitimate_interest"})
    policy = ConsentPolicy(bases, timedelta(days=30))
    li = _record(basis="legitimate_interest", evidence="LIA doc lia-2026-07")
    assert consent_block(li, policy, UK, NOW) is None
    old = _record(captured_at=NOW - timedelta(days=31))
    assert consent_block(old, policy, UK, NOW) == ("held", "consent_stale")
    with pytest.raises(ValueError):
        ConsentPolicy(frozenset())
    with pytest.raises(ValueError):
        ConsentPolicy(frozenset({"implied"}))
    with pytest.raises(ValueError):
        ConsentPolicy(max_age=timedelta(0))


def test_record_validation():
    with pytest.raises(ValueError):
        _record(evidence="  ")
    with pytest.raises(ValueError):
        _record(basis="implied")
    with pytest.raises(ValueError):
        _record(source="")
    with pytest.raises(ValueError):
        _record(captured_at=datetime(2026, 12, 1, 9, 0))  # naive
    with pytest.raises(ValueError):
        _record(withdrawn_at=NOW)  # withdrawal without its own evidence
    with pytest.raises(ValueError):
        consent_block(_record(), POLICY, UK, datetime(2026, 12, 7, 10, 0))


def test_withdrawal_is_kept_and_an_old_import_cannot_revive_it():
    rec = _record()
    gone = withdraw(rec, NOW - timedelta(hours=1), "asked not to be called by AI")
    assert withdraw(gone, NOW, "again") is gone  # first withdrawal wins
    with pytest.raises(ConsentConflict):
        merge_consent(gone, rec)  # the same opt-in re-imported
    fresh = _record(captured_at=NOW - timedelta(minutes=10), evidence="form sub_77")
    assert merge_consent(gone, fresh) == fresh  # consent captured after the withdrawal


def test_merge_is_idempotent_and_refuses_older_records():
    rec = _record()
    assert merge_consent(None, rec) == rec
    assert merge_consent(rec, rec) == rec
    older = _record(captured_at=NOW - timedelta(days=10), evidence="older form")
    with pytest.raises(ConsentConflict):
        merge_consent(rec, older)
    with pytest.raises(ValueError):
        merge_consent(rec, _record(lead_id="lead-2"))


def _task():
    engine = TaskEngine()
    lead = Lead("lead-1", phone=UK, owner_rep="rep-a")
    event = EngagementEvent("instantly", "ev-1", "lead-1", "reply", NOW, reply_class="interested")
    return engine, engine.ingest(event, lead).task


def test_dispatcher_with_policy_holds_without_consent_and_sends_nothing():
    engine, task = _task()
    provider = FakeVoiceProvider()
    records: dict[str, ConsentRecord] = {}
    d = VoiceDispatcher(
        provider,
        "agent-1",
        stop_reason=engine.stop_reason,
        consent_policy=POLICY,
        consent=records.get,
    )
    held = d.dispatch(task, NOW)
    assert (held.action, held.reason) == ("held", "consent_missing")
    assert provider.requests == []
    records["lead-1"] = _record()
    assert d.dispatch(task, NOW).action == "created"
    assert len(provider.requests) == 1


def test_withdrawal_stops_the_resend_of_an_unknown_attempt():
    engine, task = _task()
    provider = FakeVoiceProvider(script=["unknown_lost"])
    records = {"lead-1": _record()}
    d = VoiceDispatcher(
        provider, "agent-1", stop_reason=engine.stop_reason, consent_policy=POLICY,
        consent=records.get,
    )  # fmt: skip
    d.dispatch(task, NOW)
    records["lead-1"] = withdraw(records["lead-1"], NOW, "replied: no robot calls")
    again = d.dispatch(task, NOW + timedelta(minutes=1))
    assert (again.action, again.reason) == ("skipped", "consent_withdrawn")
    assert len(provider.requests) == 1


def test_dispatcher_without_policy_is_unchanged():
    engine, task = _task()
    d = VoiceDispatcher(FakeVoiceProvider(), "agent-1", stop_reason=engine.stop_reason)
    assert d.dispatch(task, NOW).action == "created"
