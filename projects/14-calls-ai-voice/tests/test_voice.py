"""AI voice dispatch: gates before create, own idempotency key, unknown never redialled blind."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from calls import EngagementEvent, Lead, TaskEngine
from calls.hours import CallingHours
from calls.voice import (
    FakeVoiceProvider,
    VoiceDispatcher,
    attempt_key,
    window_end,
)

MON_10_UTC = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)  # Monday, 10:00 London
UK = "+442079460001"


def _engine_with_task(phone: str = UK, timezone: str | None = None):
    engine = TaskEngine()
    lead = Lead("lead-1", phone=phone, owner_rep="rep-a", timezone=timezone)
    event = EngagementEvent(
        "instantly", "ev-1", "lead-1", "reply", MON_10_UTC, reply_class="interested"
    )
    task = engine.ingest(event, lead).task
    return engine, task


def _dispatcher(engine, provider, **kw) -> VoiceDispatcher:
    return VoiceDispatcher(provider, "agent-1", stop_reason=engine.stop_reason, **kw)


def test_creates_once_per_attempt_key_and_reports_in_flight_after():
    engine, task = _engine_with_task()
    provider = FakeVoiceProvider()
    d = _dispatcher(engine, provider)
    first = d.dispatch(task, MON_10_UTC, {"first_name": "Ada"})
    assert first.action == "created"
    assert first.attempt.state == "queued"  # 202 PENDING: async create is a normal state
    assert first.attempt.provider_call_id == "call_1"
    assert provider.requests[0].context == {"first_name": "Ada"}
    again = d.dispatch(task, MON_10_UTC + timedelta(minutes=5))
    assert again.action == "in_flight"
    assert len(provider.requests) == 1
    assert provider.placed == {UK: 1}


def test_key_is_stable_per_attempt_and_changes_after_a_callback():
    engine, task = _engine_with_task()
    k0 = attempt_key(task)
    assert attempt_key(task) == k0
    engine.schedule_callback(task.task_id, MON_10_UTC, MON_10_UTC + timedelta(hours=2))
    engine.release_due(MON_10_UTC + timedelta(hours=2))
    assert attempt_key(task) != k0


def test_stopped_lead_dnc_and_closed_task_create_nothing():
    engine, task = _engine_with_task()
    provider = FakeVoiceProvider()
    d = _dispatcher(engine, provider, dnc={UK})
    assert d.dispatch(task, MON_10_UTC).reason == "do_not_call"

    d = _dispatcher(engine, provider)
    engine.ingest(
        EngagementEvent("crm", "ev-2", "lead-1", "unsubscribe", MON_10_UTC),
        Lead("lead-1", phone=UK, owner_rep="rep-a"),
    )
    decision = d.dispatch(task, MON_10_UTC)
    assert decision.action == "skipped"
    assert decision.reason == "task is cancelled"
    assert provider.requests == []


def test_lead_stopped_while_task_still_open_is_checked_too():
    engine, task = _engine_with_task()
    provider = FakeVoiceProvider()
    d = VoiceDispatcher(provider, "agent-1", stop_reason=lambda lead: "meeting_booked")
    decision = d.dispatch(task, MON_10_UTC)
    assert (decision.action, decision.reason) == ("skipped", "lead stopped: meeting_booked")
    assert provider.requests == []


def test_calling_hours_hold_and_expiry_capped_at_window_end():
    hours = CallingHours()  # mon-fri 09:00-18:00
    engine, task = _engine_with_task()
    provider = FakeVoiceProvider()
    d = _dispatcher(engine, provider, hours=hours, lifetime=timedelta(hours=4))
    sat = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
    assert d.dispatch(task, sat).reason == "outside_calling_hours"

    late = datetime(2026, 12, 7, 16, 30, tzinfo=UTC)  # 16:30 London: 1.5 h of window left
    decision = d.dispatch(task, late)
    assert decision.action == "created"
    assert decision.attempt.expires_at == datetime(2026, 12, 7, 18, 0, tzinfo=UTC)
    assert provider.requests[0].expires_at == decision.attempt.expires_at


def test_window_closing_and_unknown_zone_are_held():
    hours = CallingHours()
    engine, task = _engine_with_task()
    d = _dispatcher(engine, FakeVoiceProvider(), hours=hours)
    closing = datetime(2026, 12, 7, 17, 59, 30, tzinfo=UTC)
    assert d.dispatch(task, closing).reason == "calling_window_closing"

    engine, us_task = _engine_with_task(phone="+12025550101")
    d = _dispatcher(engine, FakeVoiceProvider(), hours=hours)
    assert d.dispatch(us_task, MON_10_UTC).reason == "timezone_unknown"


def test_window_end_uses_lead_zone():
    hours = CallingHours()
    end = window_end(
        hours, "+12025550101", "America/New_York", datetime(2026, 12, 7, 15, tzinfo=UTC)
    )
    assert end == datetime(2026, 12, 7, 23, 0, tzinfo=UTC)


def test_rejected_is_not_retried():
    engine, task = _engine_with_task()
    provider = FakeVoiceProvider(script=["reject"])
    d = _dispatcher(engine, provider)
    assert d.dispatch(task, MON_10_UTC).action == "rejected"
    later = d.dispatch(task, MON_10_UTC + timedelta(minutes=10))
    assert (later.action, later.reason) == ("in_flight", "rejected")
    assert len(provider.requests) == 1


def test_unknown_with_native_key_is_resent_with_the_same_key_and_rings_once():
    engine, task = _engine_with_task()
    provider = FakeVoiceProvider(native_idempotency=True, script=["unknown_sent"])
    d = _dispatcher(engine, provider)
    assert d.dispatch(task, MON_10_UTC).action == "outcome_unknown"
    retry = d.dispatch(task, MON_10_UTC + timedelta(minutes=1))
    assert (retry.action, retry.reason) == ("created", "already created at provider")
    assert retry.attempt.sends == 2
    assert {r.idempotency_key for r in provider.requests} == {attempt_key(task)}
    assert provider.placed == {UK: 1}


def test_unknown_without_native_key_is_looked_up_and_adopted():
    engine, task = _engine_with_task()
    provider = FakeVoiceProvider(native_idempotency=False, can_lookup=True, script=["unknown_sent"])
    d = _dispatcher(engine, provider)
    d.dispatch(task, MON_10_UTC)
    adopted = d.dispatch(task, MON_10_UTC + timedelta(minutes=1))
    assert adopted.action == "adopted"
    assert adopted.attempt.provider_call_id == "call_1"
    assert len(provider.requests) == 1
    assert provider.placed == {UK: 1}


def test_unknown_not_found_by_lookup_is_resent():
    engine, task = _engine_with_task()
    provider = FakeVoiceProvider(native_idempotency=False, can_lookup=True, script=["unknown_lost"])
    d = _dispatcher(engine, provider)
    d.dispatch(task, MON_10_UTC)
    retry = d.dispatch(task, MON_10_UTC + timedelta(minutes=1))
    assert retry.action == "created"
    assert provider.placed == {UK: 1}


def test_unknown_without_native_key_or_lookup_is_never_redialled():
    engine, task = _engine_with_task()
    provider = FakeVoiceProvider(
        native_idempotency=False, can_lookup=False, script=["unknown_sent"]
    )
    d = _dispatcher(engine, provider)
    d.dispatch(task, MON_10_UTC)
    for minutes in (1, 30):
        decision = d.dispatch(task, MON_10_UTC + timedelta(minutes=minutes))
        assert decision.action == "needs_review"
    assert len(provider.requests) == 1


def test_unknown_attempt_still_passes_the_gates_before_any_resend():
    engine, task = _engine_with_task()
    provider = FakeVoiceProvider(script=["unknown_lost"])
    d = _dispatcher(engine, provider, dnc=set())
    d.dispatch(task, MON_10_UTC)
    d.dnc = {UK}  # DNC learned in between
    decision = d.dispatch(task, MON_10_UTC + timedelta(minutes=1))
    assert decision.reason == "do_not_call"
    assert decision.attempt.state == "outcome_unknown"
    assert len(provider.requests) == 1


def test_record_status_moves_forward_and_final_states_stick():
    engine, task = _engine_with_task()
    d = _dispatcher(engine, FakeVoiceProvider())
    key = d.dispatch(task, MON_10_UTC).attempt.idempotency_key
    t = MON_10_UTC + timedelta(minutes=2)
    assert d.record_status(key, "INITIATED", t).state == "in_progress"
    assert d.record_status(key, "COMPLETED", t, call_id="9001").state == "completed"
    late = d.record_status(key, "IN_PROGRESS", t)  # out of order
    assert late.state == "completed"
    assert late.provider_call_id == "9001"
    odd = d.record_status(key, "TELEPORTED", t)
    assert odd.state == "completed"
    assert "unmapped" in odd.detail


def test_config_and_time_validation():
    with pytest.raises(ValueError):
        VoiceDispatcher(FakeVoiceProvider(), "")
    with pytest.raises(ValueError):
        VoiceDispatcher(FakeVoiceProvider(), "agent-1", lifetime=timedelta(seconds=30))
    engine, task = _engine_with_task()
    with pytest.raises(ValueError):
        _dispatcher(engine, FakeVoiceProvider()).dispatch(task, datetime(2026, 12, 7, 10))
