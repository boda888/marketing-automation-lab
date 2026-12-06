import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from calls import CallStore, EngagementEvent, Lead, QueueEntry, TriggerRules, plan_queue_sync
from calls.store import task_from_doc, task_to_doc

T0 = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
LEAD = Lead("lead-1", phone="+44 20 7946 0001", owner_rep="rep-a")
P1 = "+442079460001"


def ev(eid, kind, at=T0, lead="lead-1", **kw):
    return EngagementEvent("instantly", eid, lead, kind, at, campaign="c1", **kw)


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "calls.db"


def test_task_round_trips_through_its_document():
    store = CallStore(":memory:")
    with store.engine() as eng:
        task = eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD).task
        eng.schedule_callback(task.task_id, T0 + timedelta(hours=1), T0 + timedelta(days=1))
    back = task_from_doc(task_to_doc(task))
    assert back == task
    assert back.callback_at == T0 + timedelta(days=1)
    assert back.evidence == [("instantly", "r1", "reply")]


def test_task_survives_a_restart(db_path):
    with CallStore(db_path) as store, store.engine() as eng:
        task_id = eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD).task.task_id
    with CallStore(db_path) as store:
        eng = store.load_engine()
        assert eng.tasks[task_id].state == "call"
        assert eng.open_task("lead-1").task_id == task_id


def test_redelivered_event_after_restart_is_a_duplicate(db_path):
    with CallStore(db_path) as store, store.engine() as eng:
        eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD)
    with CallStore(db_path) as store, store.engine() as eng:
        d = eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD)
        assert d.action == "duplicate_event"
        assert len(eng.tasks) == 1


def test_stopped_lead_stays_stopped_after_restart(db_path):
    with CallStore(db_path) as store, store.engine() as eng:
        eng.ingest(ev("u1", "unsubscribe"), LEAD)
    with CallStore(db_path) as store, store.engine() as eng:
        d = eng.ingest(ev("r2", "reply", T0 + timedelta(days=30), reply_class="interested"), LEAD)
        assert d.action == "skipped"
        assert d.reason == "lead stopped: unsubscribe"
        assert eng.tasks == {}


def test_open_counts_span_restarts(db_path):
    rules = TriggerRules(min_opens=3)
    for i in range(2):
        with CallStore(db_path, rules) as store, store.engine() as eng:
            d = eng.ingest(ev(f"o{i}", "open", T0 + timedelta(hours=i)), LEAD)
            assert d.action == "not_triggered"
    with CallStore(db_path, rules) as store, store.engine() as eng:
        d = eng.ingest(ev("o2", "open", T0 + timedelta(hours=2)), LEAD)
    assert d.action == "created"
    assert [e[1] for e in d.task.evidence] == ["o0", "o1", "o2"]


def test_exception_rolls_back_everything(db_path):
    store = CallStore(db_path)
    with pytest.raises(RuntimeError), store.engine() as eng:
        eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD)
        raise RuntimeError("vendor call failed")
    eng = store.load_engine()
    assert eng.tasks == {}
    with store.engine() as eng:  # the event was not marked seen either
        assert eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD).action == "created"


def test_completion_and_cooldown_persist(db_path):
    with CallStore(db_path) as store, store.engine() as eng:
        task = eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD).task
        assert eng.complete(task.task_id, "no_answer", T0 + timedelta(hours=1)) == "continue"
    with CallStore(db_path) as store, store.engine() as eng:
        assert eng.tasks[task.task_id].state == "done"
        assert eng.tasks[task.task_id].outcome == "no_answer"
        d = eng.ingest(ev("v1", "site_visit", T0 + timedelta(days=2), url="/pricing"), LEAD)
        assert d.action == "cooldown"


def test_only_changed_tasks_are_rewritten(db_path):
    store = CallStore(db_path)
    other = Lead("lead-2", phone="+44 20 7946 0002", owner_rep="rep-a")
    with store.engine() as eng:
        t1 = eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD).task
        eng.ingest(ev("r2", "reply", lead="lead-2", reply_class="question"), other)
    changes = store._db.total_changes
    with store.engine() as eng:
        eng.complete(t1.task_id, "meeting", T0 + timedelta(hours=1))
    # one task row + one stopped_leads row; the untouched task is not rewritten
    assert store._db.total_changes - changes == 2


def test_second_writer_waits_then_fails_instead_of_overwriting(db_path):
    first = CallStore(db_path)
    second = CallStore(db_path, busy_timeout=0.05)
    with first.engine() as eng:
        eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD)
        with pytest.raises(sqlite3.OperationalError, match="locked"), second.engine():
            pass
    assert len(second.load_engine().tasks) == 1


def test_prune_events_drops_only_events_outside_the_window(db_path):
    store = CallStore(db_path, TriggerRules(window_hours=72))
    with store.engine() as eng:
        eng.ingest(ev("o1", "open", T0), LEAD)
        eng.ingest(ev("o2", "open", T0 + timedelta(days=5)), LEAD)
    assert store.prune_events(T0 + timedelta(days=5)) == 1
    with store.engine() as eng:
        assert [e.event_id for e in eng._events["lead-1"]] == ["o2"]
        assert eng.ingest(ev("o1", "open", T0), LEAD).action == "duplicate_event"
    with pytest.raises(ValueError):
        store.prune_events(datetime(2026, 12, 7))


def test_phone_map_persists_and_joins_late_disposition(db_path):
    with CallStore(db_path) as store:
        with store.engine() as eng:
            task = eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD).task
        plan = plan_queue_sync(
            store.load_engine().tasks.values(), {"rep-a": []}, store.load_phone_map(), T0
        )
        assert plan.add == {"rep-a": [P1]}
        with store.phone_map() as pm:
            pm.apply(plan)
        with store.engine() as eng:
            eng.complete(task.task_id, "connected", T0 + timedelta(hours=2))
    with CallStore(db_path) as store:
        row = store.load_phone_map().lookup_number("442079460001")
        assert row is None  # no country code in raw digits without '+' is not guessed
        row = store.load_phone_map().lookup_number("+44 20 7946 0001")
        assert (row.lead_id, row.task_id, row.rep_id) == ("lead-1", task.task_id, "rep-a")
        # next sync against the live queue removes the closed task's entry; map row stays
        plan = plan_queue_sync(
            store.load_engine().tasks.values(),
            {"rep-a": [QueueEntry(7, P1, True, T0)]},
            store.load_phone_map(),
            T0 + timedelta(hours=3),
        )
        assert [(r.entry_id, r.reason) for r in plan.remove] == [(7, "task_closed")]
        assert plan.foreign == []


def test_phone_map_rolls_back_when_vendor_step_fails(db_path):
    store = CallStore(db_path)
    with store.engine() as eng:
        eng.ingest(ev("r1", "reply", reply_class="interested"), LEAD)
    plan = plan_queue_sync(store.load_engine().tasks.values(), {}, store.load_phone_map(), T0)
    with pytest.raises(RuntimeError), store.phone_map() as pm:
        pm.apply(plan)
        raise RuntimeError("POST phone_numbers returned 500")
    assert store.load_phone_map().rows == {}
