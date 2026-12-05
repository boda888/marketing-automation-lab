from datetime import UTC, datetime, timedelta

import pytest
from calls import EngagementEvent, Lead, PhoneMap, QueueEntry, TaskEngine, plan_queue_sync

T0 = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
P1, P2, P3 = "+442079460001", "+442079460002", "+442079460003"


def engine_with(*leads):
    eng = TaskEngine()
    tasks = {}
    for i, lead in enumerate(leads):
        e = EngagementEvent(
            "instantly", f"r{i}", lead.lead_id, "reply", T0, reply_class="interested"
        )
        tasks[lead.lead_id] = eng.ingest(e, lead).task
    return eng, tasks


def entry(eid, number, called=False, minutes=0):
    return QueueEntry(eid, number, called, T0 + timedelta(minutes=minutes))


def test_new_task_is_added_to_owner_queue_and_mapped():
    eng, tasks = engine_with(Lead("l1", "+44 20 7946 0001", "rep-a"))
    pm = PhoneMap()
    plan = plan_queue_sync(eng.tasks.values(), {"rep-a": []}, pm, T0)
    assert plan.add == {"rep-a": [P1]}
    assert plan.remove == []
    pm.apply(plan)
    assert pm.lookup_number("+44 (20) 7946-0001").lead_id == "l1"
    assert pm.get(P1).task_id == tasks["l1"].task_id


def test_sync_is_idempotent_against_the_live_queue():
    eng, _ = engine_with(Lead("l1", P1, "rep-a"))
    pm = PhoneMap()
    pm.apply(plan_queue_sync(eng.tasks.values(), {"rep-a": []}, pm, T0))
    # the add landed: the queue now holds it in Aircall's own formatting
    plan = plan_queue_sync(eng.tasks.values(), {"rep-a": [entry(11, "+44 20 7946 0001")]}, pm, T0)
    assert plan.is_empty
    # the add was lost: planned again, never assumed
    plan = plan_queue_sync(eng.tasks.values(), {"rep-a": []}, pm, T0)
    assert plan.add == {"rep-a": [P1]}


def test_closed_task_is_removed_from_queue():
    eng, tasks = engine_with(Lead("l1", P1, "rep-a"))
    pm = PhoneMap()
    pm.apply(plan_queue_sync(eng.tasks.values(), {"rep-a": []}, pm, T0))
    meeting = EngagementEvent("hubspot", "m1", "l1", "meeting_booked", T0 + timedelta(hours=1))
    eng.ingest(meeting, Lead("l1", P1, "rep-a"))
    plan = plan_queue_sync(eng.tasks.values(), {"rep-a": [entry(11, P1)]}, pm, T0)
    assert [(r.entry_id, r.reason) for r in plan.remove] == [(11, "task_closed")]
    assert plan.add == {}
    # the map row stays so a late disposition still joins back to the lead
    pm.apply(plan)
    assert pm.lookup_number(P1).task_id == tasks["l1"].task_id


def test_pending_callback_is_taken_out_and_requeued_when_due():
    eng, tasks = engine_with(Lead("l1", P1, "rep-a"))
    t = tasks["l1"]
    pm = PhoneMap()
    pm.apply(plan_queue_sync(eng.tasks.values(), {"rep-a": []}, pm, T0))
    eng.schedule_callback(t.task_id, T0 + timedelta(hours=1), T0 + timedelta(days=1))
    plan = plan_queue_sync(eng.tasks.values(), {"rep-a": [entry(11, P1, called=True)]}, pm, T0)
    assert [(r.entry_id, r.reason) for r in plan.remove] == [(11, "callback_pending")]
    eng.release_due(T0 + timedelta(days=1))
    plan = plan_queue_sync(eng.tasks.values(), {"rep-a": []}, pm, T0 + timedelta(days=1))
    assert plan.add == {"rep-a": [P1]}


def test_called_entry_awaits_outcome_and_is_not_readded():
    eng, tasks = engine_with(Lead("l1", P1, "rep-a"))
    pm = PhoneMap()
    pm.apply(plan_queue_sync(eng.tasks.values(), {"rep-a": []}, pm, T0))
    plan = plan_queue_sync(eng.tasks.values(), {"rep-a": [entry(11, P1, called=True)]}, pm, T0)
    assert plan.awaiting_outcome == [tasks["l1"].task_id]
    assert plan.add == {} and plan.remove == []


def test_reassignment_moves_the_entry():
    eng, tasks = engine_with(Lead("l1", P1, "rep-a"))
    pm = PhoneMap()
    pm.apply(plan_queue_sync(eng.tasks.values(), {"rep-a": []}, pm, T0))
    eng.reassign(tasks["l1"].task_id, "rep-b", T0 + timedelta(hours=1))
    queues = {"rep-a": [entry(11, P1)], "rep-b": []}
    plan = plan_queue_sync(eng.tasks.values(), queues, pm, T0)
    assert [(r.rep_id, r.reason) for r in plan.remove] == [("rep-a", "reassigned")]
    assert plan.add == {"rep-b": [P1]}
    pm.apply(plan)
    assert pm.get(P1).rep_id == "rep-b"
    # if the DELETE on rep-a failed, the next run still removes it (number is lab-managed)
    queues = {"rep-a": [entry(11, P1)], "rep-b": [entry(21, P1)]}
    plan = plan_queue_sync(eng.tasks.values(), queues, pm, T0)
    assert [(r.rep_id, r.reason) for r in plan.remove] == [("rep-a", "reassigned")]
    assert plan.add == {}


def test_shared_switchboard_number_is_queued_for_nobody():
    eng, _ = engine_with(Lead("l1", P1, "rep-a"), Lead("l2", "+44 20 7946 0001", "rep-b"))
    pm = PhoneMap()
    plan = plan_queue_sync(eng.tasks.values(), {"rep-a": [], "rep-b": []}, pm, T0)
    assert plan.add == {}
    assert plan.conflicts == {P1: ["l1", "l2"]}


def test_shared_number_already_queued_by_lab_is_removed():
    eng, _ = engine_with(Lead("l1", P1, "rep-a"))
    pm = PhoneMap()
    pm.apply(plan_queue_sync(eng.tasks.values(), {"rep-a": []}, pm, T0))
    eng.ingest(
        EngagementEvent("instantly", "x", "l2", "reply", T0, reply_class="question"),
        Lead("l2", P1, "rep-b"),
    )
    plan = plan_queue_sync(eng.tasks.values(), {"rep-a": [entry(11, P1)], "rep-b": []}, pm, T0)
    assert [(r.entry_id, r.reason) for r in plan.remove] == [(11, "shared_phone")]
    assert plan.add == {}


def test_foreign_entries_are_reported_never_removed():
    eng, _ = engine_with(Lead("l1", P1, "rep-a"))
    pm = PhoneMap()
    queues = {"rep-a": [entry(5, P3), entry(6, "call reception")]}
    plan = plan_queue_sync(eng.tasks.values(), queues, pm, T0)
    assert plan.foreign == [("rep-a", 5, P3), ("rep-a", 6, "call reception")]
    assert plan.remove == []
    assert plan.add == {"rep-a": [P1]}


def test_hand_added_entry_for_an_open_task_is_adopted():
    eng, tasks = engine_with(Lead("l1", P1, "rep-a"))
    pm = PhoneMap()
    plan = plan_queue_sync(eng.tasks.values(), {"rep-a": [entry(7, "0044 20 7946 0001")]}, pm, T0)
    assert plan.add == {} and plan.foreign == []
    assert plan.map_upserts[P1].task_id == tasks["l1"].task_id


def test_duplicate_entries_trimmed_to_oldest():
    eng, _ = engine_with(Lead("l1", P1, "rep-a"))
    pm = PhoneMap()
    queues = {"rep-a": [entry(12, P1, minutes=5), entry(11, P1, minutes=0)]}
    plan = plan_queue_sync(eng.tasks.values(), queues, pm, T0)
    assert [(r.entry_id, r.reason) for r in plan.remove] == [(12, "duplicate_entry")]


def test_as_of_must_be_aware():
    with pytest.raises(ValueError):
        plan_queue_sync([], {}, PhoneMap(), datetime(2026, 12, 7))
