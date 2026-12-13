"""Voice attempt ledger in SQLite: claim before send, no blind redial after a crash."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest
from calls import CallStore, EngagementEvent, Lead, TaskEngine
from calls.hours import CallingHours
from calls.store import attempt_from_doc, attempt_to_doc
from calls.voice import FakeVoiceProvider, VoiceCallRequest, VoiceDispatcher, attempt_key

T0 = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)  # Monday, 10:00 London
UK = "+442079460001"


class Crash(BaseException):
    """The process dies while the create request is in flight."""


@dataclass
class CrashingProvider(FakeVoiceProvider):
    """Places the call, then the process dies before the answer is read."""

    crash: bool = True
    seen_rows: list[tuple] = field(default_factory=list)
    db_path: str = ""

    def create_call(self, request: VoiceCallRequest):
        if self.db_path:  # what a second process would see while the request is in flight
            with sqlite3.connect(self.db_path) as other:
                self.seen_rows.extend(
                    other.execute("SELECT state, sends, claim_until FROM voice_attempts")
                )
        result = super().create_call(request)
        if self.crash:
            self.crash = False
            raise Crash()
        return result


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "calls.db")


def _task():
    engine = TaskEngine()
    lead = Lead("lead-1", phone=UK, owner_rep="rep-a")
    event = EngagementEvent("instantly", "ev-1", "lead-1", "reply", T0, reply_class="interested")
    return engine.ingest(event, lead).task


def _d(provider, **kw) -> VoiceDispatcher:
    return VoiceDispatcher(provider, "agent-1", **kw)


def test_attempt_round_trips_through_its_document(db_path):
    task = _task()
    with CallStore(db_path) as store:
        decision = store.dispatch_voice(_d(FakeVoiceProvider()), task, T0, {"first_name": "Ada"})
    assert attempt_from_doc(attempt_to_doc(decision.attempt)) == decision.attempt


def test_ledger_survives_a_restart_and_nothing_is_sent_twice(db_path):
    task = _task()
    provider = FakeVoiceProvider()
    with CallStore(db_path) as store:
        assert store.dispatch_voice(_d(provider), task, T0).action == "created"
    with CallStore(db_path) as store:  # new process, empty in-memory ledger
        again = store.dispatch_voice(_d(provider), task, T0 + timedelta(minutes=5))
        assert (again.action, again.reason) == ("in_flight", "queued")
        [stored] = store.voice_attempts()
    assert len(provider.requests) == 1
    assert (stored.state, stored.provider_call_id, stored.sends) == ("queued", "call_1", 1)


def test_claim_is_committed_before_the_request_leaves(db_path):
    task = _task()
    provider = CrashingProvider(crash=False, db_path=db_path)
    with CallStore(db_path) as store:
        store.dispatch_voice(_d(provider), task, T0)
        state_after = store.voice_attempts()[0].state
    [(state, sends, claim_until)] = provider.seen_rows
    assert (state, sends) == ("outcome_unknown", 1)
    assert claim_until == (T0 + timedelta(minutes=2)).timestamp()
    assert state_after == "queued"


def test_crash_mid_request_leaves_outcome_unknown_and_is_never_redialled_blind(db_path):
    task = _task()
    provider = CrashingProvider(native_idempotency=False, can_lookup=False)
    with CallStore(db_path) as store, pytest.raises(Crash):
        store.dispatch_voice(_d(provider), task, T0)
    with CallStore(db_path) as store:
        [left] = store.voice_attempts("outcome_unknown")
        assert left.sends == 1
        early = store.dispatch_voice(_d(provider), task, T0 + timedelta(minutes=1))
        assert (early.action, early.reason) == ("in_flight", "send claimed elsewhere")
        late = store.dispatch_voice(_d(provider), task, T0 + timedelta(minutes=3))
        assert late.action == "needs_review"
        assert store.voice_attempts("outcome_unknown")[0].detail.startswith("provider cannot")
    assert provider.placed == {UK: 1}
    assert len(provider.requests) == 1


def test_crash_with_native_key_is_resent_with_the_same_key_and_rings_once(db_path):
    task = _task()
    provider = CrashingProvider(native_idempotency=True)
    with CallStore(db_path) as store, pytest.raises(Crash):
        store.dispatch_voice(_d(provider), task, T0)
    with CallStore(db_path) as store:
        retry = store.dispatch_voice(_d(provider), task, T0 + timedelta(minutes=3))
        assert (retry.action, retry.reason) == ("created", "already created at provider")
        assert store.voice_attempts()[0].sends == 2
    assert provider.placed == {UK: 1}
    assert {r.idempotency_key for r in provider.requests} == {attempt_key(task)}


def test_crash_with_lookup_adopts_the_call_it_finds(db_path):
    task = _task()
    provider = CrashingProvider(native_idempotency=False, can_lookup=True)
    with CallStore(db_path) as store, pytest.raises(Crash):
        store.dispatch_voice(_d(provider), task, T0)
    with CallStore(db_path) as store:
        adopted = store.dispatch_voice(_d(provider), task, T0 + timedelta(minutes=3))
        assert adopted.action == "adopted"
        [stored] = store.voice_attempts()
    assert (stored.state, stored.provider_call_id) == ("queued", "call_1")
    assert len(provider.requests) == 1


def test_a_second_process_during_the_send_creates_nothing(db_path):
    task = _task()
    second = FakeVoiceProvider()
    answers = []

    @dataclass
    class Racing(FakeVoiceProvider):
        def create_call(self, request):
            with CallStore(db_path) as other:  # schedule tick in another process
                answers.append(other.dispatch_voice(_d(second), task, T0))
            return super().create_call(request)

    with CallStore(db_path) as store:
        first = store.dispatch_voice(_d(Racing()), task, T0)
    assert first.action == "created"
    assert (answers[0].action, answers[0].reason) == ("in_flight", "send claimed elsewhere")
    assert second.requests == []


def test_lost_compare_and_set_sends_nothing(db_path):
    """Process A loads an expired unknown, process B resends meanwhile -> A must not send."""
    task = _task()
    first = CrashingProvider(native_idempotency=False, can_lookup=True, script=["unknown_lost"])
    first.crash = False
    with CallStore(db_path) as store:
        assert store.dispatch_voice(_d(first), task, T0).action == "outcome_unknown"
    native = FakeVoiceProvider(native_idempotency=True)

    @dataclass
    class SlowLookup(FakeVoiceProvider):
        def lookup(self, key):
            with CallStore(db_path) as other:  # B wins the race while A is looking
                assert other.dispatch_voice(_d(native), task, T0).action == "created"
            return None  # A found nothing and would resend

    a_provider = SlowLookup(native_idempotency=False, can_lookup=True)
    with CallStore(db_path) as store:
        decision = store.dispatch_voice(_d(a_provider), task, T0 + timedelta(minutes=3))
        [stored] = store.voice_attempts()
    assert (decision.action, decision.reason) == ("in_flight", "send claimed elsewhere")
    assert a_provider.requests == []
    assert (stored.state, stored.sends) == ("queued", 2)


def test_held_or_skipped_dispatch_writes_no_row(db_path):
    task = _task()
    provider = FakeVoiceProvider()
    evening = datetime(2026, 12, 7, 20, 0, tzinfo=UTC)
    with CallStore(db_path) as store:
        held = store.dispatch_voice(_d(provider, hours=CallingHours()), task, evening)
        skipped = store.dispatch_voice(_d(provider, dnc={UK}), task, T0)
        assert (held.action, skipped.reason) == ("held", "do_not_call")
        assert store.voice_attempts() == []
    assert provider.requests == []


def test_rejected_is_stored_and_not_retried_after_restart(db_path):
    task = _task()
    provider = FakeVoiceProvider(script=["reject"])
    with CallStore(db_path) as store:
        assert store.dispatch_voice(_d(provider), task, T0).action == "rejected"
    with CallStore(db_path) as store:
        later = store.dispatch_voice(_d(provider), task, T0 + timedelta(hours=1))
        assert (later.action, later.reason) == ("in_flight", "rejected")
    assert len(provider.requests) == 1


def test_stored_ledger_overrides_a_stale_in_memory_one(db_path):
    task = _task()
    provider = FakeVoiceProvider()
    dispatcher = _d(provider)
    with CallStore(db_path) as store:
        store.dispatch_voice(dispatcher, task, T0)
        key = attempt_key(task)
        store.record_voice_status(key, "COMPLETED", T0 + timedelta(minutes=4))
        dispatcher.attempts[key].state = "outcome_unknown"  # stale memory
        again = store.dispatch_voice(dispatcher, task, T0 + timedelta(minutes=5))
    assert (again.action, again.reason) == ("in_flight", "completed")
    assert len(provider.requests) == 1


def test_record_voice_status_persists_and_final_states_stick(db_path):
    task = _task()
    with CallStore(db_path) as store:
        store.dispatch_voice(_d(FakeVoiceProvider()), task, T0)
        key = attempt_key(task)
        store.record_voice_status(key, "INITIATED", T0 + timedelta(seconds=30), "call_9")
        store.record_voice_status(key, "COMPLETED", T0 + timedelta(minutes=3))
        late = store.record_voice_status(key, "IN_PROGRESS", T0 + timedelta(minutes=4))
        assert (late.state, late.provider_call_id) == ("completed", "call_9")
        odd = store.record_voice_status(key, "TELEPORTED", T0 + timedelta(minutes=5))
        assert odd.state == "completed" and "unmapped" in odd.detail
        with pytest.raises(KeyError):
            store.record_voice_status("vc_never", "COMPLETED", T0)
    with CallStore(db_path) as store:
        assert [a.state for a in store.voice_attempts("completed")] == ["completed"]


def test_dispatch_voice_validates_time_and_claim(db_path):
    task = _task()
    with CallStore(db_path) as store:
        with pytest.raises(ValueError):
            store.dispatch_voice(_d(FakeVoiceProvider()), task, datetime(2026, 12, 7, 10))
        with pytest.raises(ValueError):
            store.dispatch_voice(_d(FakeVoiceProvider()), task, T0, claim=timedelta(0))
