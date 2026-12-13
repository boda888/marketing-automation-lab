"""Leased hold on the e-mail step around a call: pause, resume / stop by outcome, reconcile."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from calls.hold import Hold, HoldPlanner, SequenceRef, build_request

NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
SL = SequenceRef("smartlead", "101", "5001")
LL = SequenceRef("lemlist", "cam_A", "lea_1")
IN = SequenceRef("instantly", "camp-1", "lead-uuid-1")


def _held(planner: HoldPlanner, ref: SequenceRef = SL) -> Hold:
    hold, action = planner.on_task_open("task-1", ref, NOW)
    assert action.kind == "pause"
    assert hold is not None
    return hold


def test_ref_rejects_unknown_vendor_and_missing_ids():
    with pytest.raises(ValueError, match="unknown sequencer"):
        SequenceRef("outreach", "1", "2")
    with pytest.raises(ValueError, match="required"):
        SequenceRef("smartlead", " ", "2")


def test_lease_must_be_positive():
    with pytest.raises(ValueError, match="stall"):
        HoldPlanner(lease=timedelta(0))
    with pytest.raises(ValueError):
        HoldPlanner(resume_delay_days=-1)


def test_task_open_pauses_with_a_lease():
    hold = _held(HoldPlanner(lease=timedelta(days=2)))
    assert hold.state == "held"
    assert hold.expires_at == NOW + timedelta(days=2)
    assert build_request(HoldPlanner().on_task_open("t", SL, NOW)[1]) == {
        "method": "POST",
        "path": "/campaigns/101/leads/5001/pause",
        "query": {},
        "body": None,
    }


def test_second_open_is_idempotent():
    planner = HoldPlanner()
    hold = _held(planner)
    again, action = planner.on_task_open("task-1", SL, NOW + timedelta(hours=1), hold)
    assert action.kind == "none" and action.reason == "already_held"
    assert again == hold


def test_instantly_hold_degrades_to_continue_not_a_fake_pause():
    hold, action = HoldPlanner().on_task_open("task-1", IN, NOW)
    assert hold is None
    assert (action.kind, action.reason) == ("none", "vendor_has_no_lead_pause")
    assert build_request(action) is None


def test_hold_is_opt_in_per_campaign():
    planner = HoldPlanner(enabled_campaigns={"999"})
    hold, action = planner.on_task_open("task-1", SL, NOW)
    assert hold is None and action.reason == "hold_not_enabled_for_campaign"


@pytest.mark.parametrize("outcome", ["no_answer", "voicemail", "connected", "wrong_number"])
def test_continue_outcomes_resume_with_smartlead_delay(outcome):
    planner = HoldPlanner(resume_delay_days=1)
    hold = _held(planner)
    ended, action = planner.on_outcome(hold, SL, outcome, NOW + timedelta(hours=3))
    assert ended.state == "released" and ended.end_reason == f"outcome_{outcome}"
    assert action.kind == "resume" and action.resume_delay_days == 1
    req = build_request(action)
    assert req["path"] == "/campaigns/101/leads/5001/resume"
    assert req["body"] == {"resume_lead_with_delay_days": 1}


def test_resume_without_delay_sends_no_body():
    planner = HoldPlanner()
    _, action = planner.on_outcome(_held(planner), SL, "no_answer", NOW)
    assert build_request(action)["body"] is None


@pytest.mark.parametrize("outcome", ["meeting", "not_interested", "do_not_call"])
def test_stop_outcomes_stop_in_this_campaign_only(outcome):
    planner = HoldPlanner()
    ended, action = planner.on_outcome(_held(planner), SL, outcome, NOW)
    assert ended.state == "stopped"
    assert action.kind == "stop"
    # per-campaign unsubscribe, never the global /leads/{id}/unsubscribe
    assert build_request(action)["path"] == "/campaigns/101/leads/5001/unsubscribe"


def test_stop_applies_even_without_a_hold():
    ended, action = HoldPlanner().on_outcome(None, IN, "meeting", NOW)
    assert ended is None and action.kind == "stop"
    assert build_request(action) == {
        "method": "PATCH",
        "path": "/leads/lead-uuid-1",
        "query": {},
        "body": {"lt_interest_status": 2},
    }
    _, action = HoldPlanner().on_outcome(None, IN, "not_interested", NOW)
    assert build_request(action)["body"] == {"lt_interest_status": -1}


def test_continue_outcome_without_hold_sends_nothing():
    ended, action = HoldPlanner().on_outcome(None, IN, "no_answer", NOW)
    assert action.kind == "none" and action.reason == "not_held"
    assert build_request(action) is None


def test_unknown_outcome_is_loud():
    with pytest.raises(ValueError, match="unknown outcome"):
        HoldPlanner().on_outcome(None, SL, "maybe", NOW)


def test_lemlist_always_sends_the_campaign_and_never_a_delay():
    planner = HoldPlanner(resume_delay_days=2)
    hold = _held(planner, LL)
    pause = build_request(planner.on_task_open("t", LL, NOW)[1])
    assert pause == {
        "method": "POST",
        "path": "/leads/pause/lea_1",
        "query": {"campaignId": "cam_A"},
        "body": None,
    }
    _, resume = planner.on_outcome(hold, LL, "voicemail", NOW)
    assert resume.resume_delay_days == 0
    assert build_request(resume)["path"] == "/leads/start/lea_1"
    assert build_request(resume)["query"] == {"campaignId": "cam_A"}


def test_lemlist_meeting_stays_paused_not_interested_is_marked():
    planner = HoldPlanner()
    _, meeting = planner.on_outcome(_held(planner, LL), LL, "meeting", NOW)
    assert build_request(meeting)["path"] == "/leads/pause/lea_1"
    _, ni = planner.on_outcome(_held(planner, LL), LL, "not_interested", NOW)
    assert build_request(ni)["path"] == "/campaigns/cam_A/leads/lea_1/notinterested"


def test_instantly_pause_or_resume_request_is_refused():
    from calls.hold import HoldAction

    with pytest.raises(ValueError, match="no per-lead pause"):
        build_request(HoldAction("pause", IN, "x"))


def test_cancelled_task_ends_hold_without_a_resume():
    planner = HoldPlanner()
    ended = planner.on_task_cancelled(_held(planner), NOW)
    assert ended.state == "stopped" and ended.end_reason == "task_cancelled_by_stop_fact"
    assert planner.on_task_cancelled(None, NOW) is None


def test_expired_lease_resumes_even_without_an_outcome():
    planner = HoldPlanner(lease=timedelta(days=2))
    hold = _held(planner)
    assert planner.expire([hold], NOW + timedelta(days=1)) == []
    [(ended, action)] = planner.expire([hold], NOW + timedelta(days=2))
    assert ended.state == "released" and ended.end_reason == "lease_expired"
    assert action.kind == "resume" and build_request(action)["body"] is None


def test_reconcile_resumes_only_what_we_paused_and_released():
    planner = HoldPlanner()
    later = NOW + timedelta(hours=5)
    released, _ = planner.on_outcome(_held(planner), SL, "no_answer", later)
    stopped_ref = SequenceRef("lemlist", "cam_A", "lea_2")
    stopped, _ = planner.on_outcome(_held(planner, stopped_ref), stopped_ref, "meeting", later)
    live_ref = SequenceRef("smartlead", "101", "5002")
    live = _held(planner, live_ref)
    never_landed_ref = SequenceRef("smartlead", "101", "5003")
    never_landed = _held(planner, never_landed_ref)
    human = SequenceRef("smartlead", "101", "9999")

    holds = {SL: released, stopped_ref: stopped, live_ref: live, never_landed_ref: never_landed}
    rec = planner.reconcile([SL, stopped_ref, live_ref, human], holds, later)
    assert [(a.ref, a.reason) for a in rec.resume] == [(SL, "resume_not_applied")]
    assert rec.foreign == (human,)
    assert rec.missing == (never_landed,)


def test_reconcile_resumes_a_held_lease_nobody_expired():
    planner = HoldPlanner(lease=timedelta(days=1))
    hold = _held(planner)
    rec = planner.reconcile([SL], {SL: hold}, NOW + timedelta(days=3))
    assert [a.reason for a in rec.resume] == ["lease_expired"]


def test_naive_timestamps_are_refused():
    with pytest.raises(ValueError, match="timezone-aware"):
        HoldPlanner().on_task_open("t", SL, datetime(2026, 12, 14, 9, 0))
