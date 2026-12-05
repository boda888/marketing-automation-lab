from datetime import UTC, datetime, timedelta

import pytest
from calls import EngagementEvent, Lead, TaskEngine, TransitionError, TriggerRules
from calls.phone import normalise_phone

T0 = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
LEAD = Lead("lead-1", phone="+44 20 7946 0001", owner_rep="rep-a")


def ev(eid, kind, at=T0, lead="lead-1", **kw):
    return EngagementEvent("instantly", eid, lead, kind, at, campaign="c1", **kw)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("+44 20 7946 0001", "+442079460001"),
        ("+1 (555) 010-0000", "+15550100000"),
        ("0044 20 7946 0001", "+442079460001"),
        ("+49.30.123456", "+4930123456"),
        ("(555) 010-0000", None),  # no country code: never guessed
        ("020 7946 0001", None),
        ("+44 20 7946 0001 ext. 12", None),
        ("+44 20 7946 0001 x12", None),
        ("Unknown", None),
        ("N/A", None),
        ("", None),
        (None, None),
        ("+0 123 4567 89", None),
        ("+1234567", None),  # too short
        ("+1234567890123456", None),  # 16 digits
    ],
)
def test_normalise_phone(raw, expected):
    assert normalise_phone(raw) == expected


def test_interested_reply_creates_task_with_evidence():
    eng = TaskEngine()
    d = eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD)
    assert d.action == "created"
    t = d.task
    assert t.state == "call" and t.rep_id == "rep-a" and t.phone == "+442079460001"
    assert t.evidence == [("instantly", "r1", "reply")]
    assert t.reason == "reply classified interested"


def test_task_id_is_deterministic():
    a = TaskEngine().ingest(ev("r1", "reply", reply_class="question"), LEAD).task
    b = TaskEngine().ingest(ev("r1", "reply", reply_class="question"), LEAD).task
    assert a.task_id == b.task_id and a.task_id.startswith("ct_")


def test_ooo_reply_and_single_open_do_not_trigger():
    eng = TaskEngine()
    assert eng.ingest(ev("r1", "reply", reply_class="ooo"), LEAD).action == "not_triggered"
    assert eng.ingest(ev("o1", "open"), LEAD).action == "not_triggered"
    assert eng.tasks == {}


def test_opens_trigger_only_inside_window():
    eng = TaskEngine(TriggerRules(min_opens=3, window_hours=72))
    assert eng.ingest(ev("o1", "open", T0), LEAD).action == "not_triggered"
    assert eng.ingest(ev("o2", "open", T0 + timedelta(hours=10)), LEAD).action == "not_triggered"
    # third open is 80 h after the first: only 2 inside the window
    d = eng.ingest(ev("o3", "open", T0 + timedelta(hours=80)), LEAD)
    assert d.action == "not_triggered"
    d = eng.ingest(ev("o4", "open", T0 + timedelta(hours=81)), LEAD)
    assert d.action == "created"
    assert [e[1] for e in d.task.evidence] == ["o2", "o3", "o4"]


def test_redelivered_event_counts_once():
    eng = TaskEngine(TriggerRules(min_opens=2))
    eng.ingest(ev("o1", "open"), LEAD)
    assert eng.ingest(ev("o1", "open"), LEAD).action == "duplicate_event"
    assert eng.tasks == {}


def test_site_visit_needs_high_intent_path():
    eng = TaskEngine()
    assert (
        eng.ingest(ev("v1", "site_visit", url="https://acme.example/blog/x"), LEAD).action
        == "not_triggered"
    )
    d = eng.ingest(ev("v2", "site_visit", url="https://acme.example/pricing?plan=pro"), LEAD)
    assert d.action == "created" and d.reason == "visited /pricing"


def test_second_trigger_appends_to_open_task():
    eng = TaskEngine()
    t = eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD).task
    d = eng.ingest(ev("v1", "site_visit", url="https://x.example/demo"), LEAD)
    assert d.action == "appended" and d.task is t
    assert len(eng.tasks) == 1
    assert ("instantly", "v1", "site_visit") in t.evidence


@pytest.mark.parametrize(
    ("lead", "reason"),
    [
        (Lead("lead-1", phone="Unknown", owner_rep="rep-a"), "no_usable_phone"),
        (Lead("lead-1", phone="(555) 010-0000", owner_rep="rep-a"), "no_usable_phone"),
        (Lead("lead-1", phone="+442079460001", owner_rep=None), "no_owner_rep"),
        (Lead("lead-1", phone="+442079460001", owner_rep="rep-a", do_not_call=True), "do_not_call"),
    ],
)
def test_unusable_lead_is_skipped_with_reason(lead, reason):
    eng = TaskEngine()
    d = eng.ingest(ev("r1", "reply", reply_class="interested"), lead)
    assert d.action == "skipped" and d.reason == reason
    assert eng.tasks == {}


@pytest.mark.parametrize(
    "stop",
    [
        {"kind": "unsubscribe"},
        {"kind": "meeting_booked"},
        {"kind": "bounce_hard"},
        {"kind": "do_not_call"},
        {"kind": "reply", "reply_class": "not_interested"},
    ],
)
def test_stop_cancels_open_task_and_blocks_new_ones(stop):
    eng = TaskEngine()
    t = eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD).task
    kind = stop.pop("kind")
    d = eng.ingest(ev("s1", kind, T0 + timedelta(hours=1), **stop), LEAD)
    assert d.action == "cancelled" and t.state == "cancelled"
    d = eng.ingest(ev("r2", "reply", T0 + timedelta(days=30), reply_class="interested"), LEAD)
    assert d.action == "skipped" and d.reason.startswith("lead stopped")


def test_stop_without_task_marks_lead():
    eng = TaskEngine()
    assert eng.ingest(ev("u1", "unsubscribe"), LEAD).action == "stopped_lead"
    d = eng.ingest(ev("r1", "reply", T0 + timedelta(hours=1), reply_class="interested"), LEAD)
    assert d.action == "skipped"


def test_complete_returns_sequence_hint_and_cooldown_applies():
    eng = TaskEngine(TriggerRules(cooldown_days=14))
    t = eng.ingest(ev("v1", "site_visit", url="https://x.example/pricing"), LEAD).task
    assert eng.complete(t.task_id, "voicemail", T0 + timedelta(hours=2)) == "continue"
    assert t.state == "done" and t.outcome == "voicemail" and t.attempts == 1
    soon = T0 + timedelta(days=3)
    d = eng.ingest(ev("v2", "site_visit", soon, url="https://x.example/demo"), LEAD)
    assert d.action == "cooldown"
    # a reply bypasses the cooldown
    d = eng.ingest(ev("r1", "reply", T0 + timedelta(days=4), reply_class="question"), LEAD)
    assert d.action == "created" and d.task.task_id != t.task_id
    # and after the cooldown other triggers work again
    eng.complete(d.task.task_id, "connected", T0 + timedelta(days=4, hours=1))
    late = T0 + timedelta(days=20)
    d = eng.ingest(ev("v3", "site_visit", late, url="https://x.example/pricing"), LEAD)
    assert d.action == "created"


@pytest.mark.parametrize("outcome", ["meeting", "do_not_call", "not_interested"])
def test_stopping_outcomes_stop_the_lead(outcome):
    eng = TaskEngine(TriggerRules(cooldown_days=0))
    t = eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD).task
    assert eng.complete(t.task_id, outcome, T0 + timedelta(hours=1)) == "stop"
    d = eng.ingest(ev("r2", "reply", T0 + timedelta(days=1), reply_class="interested"), LEAD)
    assert d.action == "skipped"


def test_unknown_outcome_refused():
    eng = TaskEngine()
    t = eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD).task
    with pytest.raises(ValueError, match="map vendor dispositions"):
        eng.complete(t.task_id, "Left msg w/ gatekeeper", T0)
    assert t.state == "call"


def test_callback_cycle_and_attempt_cap():
    eng = TaskEngine(TriggerRules(max_attempts=3))
    t = eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD).task
    eng.schedule_callback(t.task_id, T0 + timedelta(hours=1), T0 + timedelta(days=1))
    assert t.state == "callback" and t.attempts == 1
    assert eng.release_due(T0 + timedelta(hours=23)) == []
    assert eng.release_due(T0 + timedelta(days=1)) == [t]
    assert t.state == "call" and t.callback_at is None
    eng.schedule_callback(t.task_id, T0 + timedelta(days=1, hours=1), T0 + timedelta(days=2))
    eng.release_due(T0 + timedelta(days=2))
    eng.schedule_callback(t.task_id, T0 + timedelta(days=2, hours=1), T0 + timedelta(days=3))
    assert t.state == "done" and t.outcome == "max_attempts" and t.attempts == 3


def test_callback_must_be_in_future_and_tz_aware():
    eng = TaskEngine()
    t = eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD).task
    with pytest.raises(ValueError):
        eng.schedule_callback(t.task_id, T0, T0)
    with pytest.raises(ValueError):
        eng.schedule_callback(t.task_id, T0, datetime(2026, 12, 8, 9))


def test_closed_task_cannot_move():
    eng = TaskEngine()
    t = eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD).task
    eng.complete(t.task_id, "connected", T0)
    with pytest.raises(TransitionError):
        eng.complete(t.task_id, "meeting", T0)
    with pytest.raises(TransitionError):
        eng.schedule_callback(t.task_id, T0, T0 + timedelta(days=1))
    with pytest.raises(TransitionError):
        eng.reassign(t.task_id, "rep-b", T0)


def test_event_validation():
    with pytest.raises(ValueError, match="timezone"):
        EngagementEvent("s", "1", "lead-1", "open", datetime(2026, 12, 7))
    with pytest.raises(ValueError, match="unknown event kind"):
        EngagementEvent("s", "1", "lead-1", "call_me", T0)
    with pytest.raises(ValueError, match="reply_class"):
        EngagementEvent("s", "1", "lead-1", "reply", T0)
    with pytest.raises(ValueError, match="disagree"):
        TaskEngine().ingest(ev("r1", "reply", lead="lead-2", reply_class="interested"), LEAD)


def test_one_task_per_lead_across_campaigns():
    eng = TaskEngine()
    eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD)
    other = EngagementEvent(
        "smartlead", "9", "lead-1", "reply", T0, campaign="c2", reply_class="question"
    )
    assert eng.ingest(other, LEAD).action == "appended"
    assert len(eng.tasks) == 1
