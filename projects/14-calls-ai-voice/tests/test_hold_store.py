"""Holds and their vendor requests persisted in CallStore, in the task's transaction."""

from datetime import UTC, datetime, timedelta

import pytest
from calls import CallStore, EngagementEvent, Lead
from calls.hold import HoldBook, HoldPlanner, SequenceRef

T0 = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)
LEAD = Lead("lead-1", phone="+44 20 7946 0001", owner_rep="rep-a")
SL = SequenceRef("smartlead", "101", "5001")
LL = SequenceRef("lemlist", "cam_A", "lea_1")


def reply(eid="r1", at=T0):
    return EngagementEvent(
        "smartlead", eid, "lead-1", "reply", at, campaign="101", reply_class="interested"
    )


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "calls.db"


def _open(store, planner, ref=SL, at=T0):
    with store.engine_and_holds() as (engine, book):
        task = engine.ingest(reply(at=at), LEAD).task
        hold, action = planner.on_task_open(task.task_id, ref, at, book.get(ref))
        book.apply(hold, action, task.task_id, at)
    return task, book


def test_task_hold_and_pause_request_survive_a_restart(db_path):
    with CallStore(db_path) as store:
        task, book = _open(store, HoldPlanner(lease=timedelta(days=2)))
        assert [i.id for i in book.queued] == [1]
    with CallStore(db_path) as store:
        assert store.load_engine().tasks[task.task_id].state == "call"
        hold = store.load_holds().get(SL)
        assert (hold.task_id, hold.state) == (task.task_id, "held")
        assert hold.expires_at == T0 + timedelta(days=2)
        [item] = store.hold_outbox()
        assert (item.kind, item.state, item.attempts, item.task_id) == (
            "pause", "pending", 0, task.task_id,
        )  # fmt: skip
        assert item.request["path"] == "/campaigns/101/leads/5001/pause"


def test_a_failure_writes_neither_the_task_nor_the_hold(db_path):
    store = CallStore(db_path)
    with pytest.raises(RuntimeError), store.engine_and_holds() as (engine, book):
        task = engine.ingest(reply(), LEAD).task
        hold, action = HoldPlanner().on_task_open(task.task_id, SL, T0)
        book.apply(hold, action, task.task_id, T0)
        raise RuntimeError("crash before commit")
    assert store.load_engine().tasks == {}
    assert store.load_holds().holds == {}
    assert store.hold_outbox() == []


def test_second_open_queues_no_second_pause(db_path):
    store = CallStore(db_path)
    planner = HoldPlanner()
    task, _ = _open(store, planner)
    with store.holds() as book:
        hold, action = planner.on_task_open(task.task_id, SL, T0, book.get(SL))
        book.apply(hold, action, task.task_id, T0)
    assert action.reason == "already_held"
    assert len(store.hold_outbox()) == 1


def test_instantly_queues_nothing():
    store = CallStore(":memory:")
    ref = SequenceRef("instantly", "camp-1", "lead-uuid-1")
    _, book = _open(store, HoldPlanner(), ref)
    assert book.queued == [] and store.hold_outbox() == []
    assert store.load_holds().holds == {}


def test_outcome_ends_the_hold_and_queues_the_resume_in_order():
    store = CallStore(":memory:")
    planner = HoldPlanner(resume_delay_days=1)
    task, _ = _open(store, planner)
    later = T0 + timedelta(hours=3)
    with store.engine_and_holds() as (engine, book):
        engine.complete(task.task_id, "voicemail", later)
        for hold in book.held_for_task(task.task_id):
            ended, action = planner.on_outcome(hold, hold.ref, "voicemail", later)
            book.apply(ended, action, task.task_id, later)
    assert store.load_holds().get(SL).state == "released"
    pause, resume = store.hold_outbox()
    assert (pause.kind, resume.kind) == ("pause", "resume")
    assert resume.request["body"] == {"resume_lead_with_delay_days": 1}


def test_relay_claims_only_the_oldest_pending_request_per_lead():
    store = CallStore(":memory:")
    planner = HoldPlanner()
    task, _ = _open(store, planner)
    with store.holds() as book:  # the lead is also in a lemlist campaign: a second hold
        hold, action = planner.on_task_open(task.task_id, LL, T0)
        book.apply(hold, action, task.task_id, T0)
        ended, action = planner.on_outcome(book.get(SL), SL, "no_answer", T0)
        book.apply(ended, action, task.task_id, T0)
    first = store.claim_hold_actions(T0)
    assert [(i.ref.vendor, i.kind, i.attempts) for i in first] == [
        ("smartlead", "pause", 1),
        ("lemlist", "pause", 1),
    ]
    # claimed heads are not handed to a second relay, and the resume waits behind the pause
    assert store.claim_hold_actions(T0 + timedelta(seconds=5)) == []
    store.finish_hold_action(first[0].id, "sent", T0)
    [nxt] = store.claim_hold_actions(T0 + timedelta(seconds=6))
    assert (nxt.ref, nxt.kind) == (SL, "resume")


def test_retry_stays_pending_until_the_attempt_cap_then_fails():
    store = CallStore(":memory:")
    _open(store, HoldPlanner())
    at = T0
    for n in range(1, 4):
        [item] = store.claim_hold_actions(at)
        assert item.attempts == n
        done = store.finish_hold_action(item.id, "retry", at, "timeout", max_attempts=3)
        at += timedelta(minutes=1)
    assert (done.state, done.last_error) == ("failed", "timeout")
    assert store.claim_hold_actions(at) == []
    assert [i.id for i in store.hold_outbox("failed")] == [item.id]


def test_expired_claim_is_claimable_again():
    store = CallStore(":memory:")
    _open(store, HoldPlanner())
    [item] = store.claim_hold_actions(T0, claim=timedelta(minutes=2))
    assert store.claim_hold_actions(T0 + timedelta(minutes=1)) == []
    [again] = store.claim_hold_actions(T0 + timedelta(minutes=2))
    assert (again.id, again.attempts) == (item.id, 2)


def test_finish_refuses_unknown_finished_and_bad_input():
    store = CallStore(":memory:")
    _open(store, HoldPlanner())
    [item] = store.claim_hold_actions(T0)
    sent = store.finish_hold_action(item.id, "sent", T0)
    assert (sent.state, sent.sent_at) == ("sent", T0)
    with pytest.raises(ValueError, match="already sent"):
        store.finish_hold_action(item.id, "failed", T0)
    with pytest.raises(KeyError):
        store.finish_hold_action(999, "sent", T0)
    with pytest.raises(ValueError, match="unknown result"):
        store.finish_hold_action(item.id, "ok", T0)
    with pytest.raises(ValueError, match="aware"):
        store.claim_hold_actions(datetime(2026, 12, 17))


def test_expire_releases_lapsed_holds_and_queues_resumes_once():
    store = CallStore(":memory:")
    planner = HoldPlanner(lease=timedelta(days=2))
    _open(store, planner)
    assert store.expire_holds(planner, T0 + timedelta(days=1)) == []
    [item] = store.expire_holds(planner, T0 + timedelta(days=2))
    assert (item.kind, item.reason, item.id) == ("resume", "lease_expired", 2)
    assert store.load_holds().get(SL).end_reason == "lease_expired"
    assert store.expire_holds(planner, T0 + timedelta(days=3)) == []


def test_reconcile_runs_on_the_stored_book():
    store = CallStore(":memory:")
    planner = HoldPlanner()
    _open(store, planner)
    book = store.load_holds()
    foreign = SequenceRef("smartlead", "101", "9999")
    out = planner.reconcile([foreign], book.holds, T0)
    assert out.foreign == (foreign,)
    assert [h.ref for h in out.missing] == [SL]


def test_book_refuses_a_hold_for_another_ref():
    book = HoldBook()
    hold, _ = HoldPlanner().on_task_open("t", SL, T0)
    _, other = HoldPlanner().on_task_open("t", LL, T0)
    with pytest.raises(ValueError, match="different"):
        book.apply(hold, other, "t", T0)
