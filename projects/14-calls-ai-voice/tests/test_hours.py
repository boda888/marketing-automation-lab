"""Calling-hours gate: lead's local time from an explicit zone or a one-offset country."""

from __future__ import annotations

import json
from datetime import UTC, datetime, time, timedelta

import pytest
from aircall_server import FakeAircallServer
from calls import (
    CallStore,
    EngagementEvent,
    Lead,
    PhoneMap,
    QueueEntry,
    TaskEngine,
    plan_queue_sync,
)
from calls.api import create_app
from calls.cli import ConfigError, config_from_env, main
from calls.hours import (
    OUTSIDE_HOURS,
    TIMEZONE_UNKNOWN,
    CallingHours,
    lead_zone,
    phone_zone,
)
from calls.store import task_from_doc, task_to_doc
from fastapi.testclient import TestClient

MON_9_UTC = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)  # a Monday
UK, US, JP = "+442079460001", "+12025550101", "+81312345678"
HOURS = CallingHours()  # mon-fri 09:00-18:00


def test_phone_zone_only_for_one_offset_countries():
    assert phone_zone(UK).key == "Europe/London"
    assert phone_zone("+35312345678").key == "Europe/Dublin"
    assert phone_zone(JP).key == "Asia/Tokyo"
    # several offsets: never guessed
    for multi in (US, "+74951234567", "+34928123456", "+351296123456", "+61212345678"):
        assert phone_zone(multi) is None
    # country codes are prefix-free: +1 202 is not Egypt (+20)
    assert phone_zone("+12021234567") is None


def test_explicit_zone_wins_and_a_bad_one_is_not_replaced_by_the_phone():
    assert lead_zone(UK, "America/Chicago").key == "America/Chicago"
    assert lead_zone(US, "America/New_York").key == "America/New_York"
    assert lead_zone(UK, "Europe/Londn") is None  # typo is reported, not silently swapped
    assert lead_zone(UK, "  ").key == "Europe/London"


def test_hold_reason_in_lead_local_time():
    assert HOURS.hold_reason(UK, None, MON_9_UTC) is None  # 09:00 London
    assert HOURS.hold_reason(JP, None, MON_9_UTC) == OUTSIDE_HOURS  # 18:00 Tokyo, end excl.
    assert HOURS.hold_reason(US, None, MON_9_UTC) == TIMEZONE_UNKNOWN
    assert HOURS.hold_reason(US, "America/New_York", MON_9_UTC) == OUTSIDE_HOURS  # 04:00
    ny_10 = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
    assert HOURS.hold_reason(US, "America/New_York", ny_10) is None
    saturday = MON_9_UTC - timedelta(days=2)
    assert HOURS.hold_reason(UK, None, saturday) == OUTSIDE_HOURS
    # daylight saving: 08:30 UTC is 09:30 in a London summer, 08:30 in winter
    assert HOURS.hold_reason(UK, None, datetime(2026, 7, 6, 8, 30, tzinfo=UTC)) is None
    assert HOURS.hold_reason(UK, None, datetime(2026, 12, 7, 8, 30, tzinfo=UTC)) == OUTSIDE_HOURS
    with pytest.raises(ValueError):
        HOURS.hold_reason(UK, None, datetime(2026, 12, 7, 9, 0))


def test_parse_window_specs():
    assert CallingHours.parse("mon-fri 09:00-18:00") == CallingHours()
    h = CallingHours.parse(" Mon,Wed,Fri 10:00-16:30 ")
    assert h.days == (0, 2, 4) and h.start == time(10) and h.end == time(16, 30)
    assert CallingHours.parse("sat-sun 11:00-13:00").days == (5, 6)
    for bad in ("fri-mon 09:00-18:00", "mon-fri 18:00-09:00", "weekdays", "mon-fri 9-18"):
        with pytest.raises(ValueError):
            CallingHours.parse(bad)


def engine_with(*leads):
    eng = TaskEngine()
    for i, lead in enumerate(leads):
        e = EngagementEvent(
            "instantly", f"r{i}", lead.lead_id, "reply", MON_9_UTC, reply_class="interested"
        )
        eng.ingest(e, lead)
    return eng


def task_of(eng, lead_id):
    return next(t for t in eng.tasks.values() if t.lead_id == lead_id)


def test_plan_adds_only_callable_leads_and_reports_the_rest():
    eng = engine_with(
        Lead("uk", UK, "rep-a"),
        Lead("us", US, "rep-a"),
        Lead("ny", "+12025550102", "rep-a", timezone="America/New_York"),
        Lead("jp", JP, "rep-a"),
    )
    plan = plan_queue_sync(eng.tasks.values(), {"rep-a": []}, PhoneMap(), MON_9_UTC, HOURS)
    assert plan.add == {"rep-a": [UK]}
    assert plan.held == {
        task_of(eng, "us").task_id: TIMEZONE_UNKNOWN,
        task_of(eng, "ny").task_id: OUTSIDE_HOURS,
        task_of(eng, "jp").task_id: OUTSIDE_HOURS,
    }
    assert set(plan.map_upserts) == {UK}
    # no gate: everything is added, as before
    plain = plan_queue_sync(eng.tasks.values(), {"rep-a": []}, PhoneMap(), MON_9_UTC)
    assert len(plain.add["rep-a"]) == 4 and plain.held == {}


def test_queued_lead_leaves_the_queue_at_close_of_window_and_returns_next_day():
    eng = engine_with(Lead("uk", UK, "rep-a"))
    pm = PhoneMap()
    pm.apply(plan_queue_sync(eng.tasks.values(), {"rep-a": []}, pm, MON_9_UTC, HOURS))
    queued = {"rep-a": [QueueEntry(7, UK, False, MON_9_UTC)]}
    evening = MON_9_UTC + timedelta(hours=9)  # 18:00 London
    plan = plan_queue_sync(eng.tasks.values(), queued, pm, evening, HOURS)
    assert [(r.entry_id, r.reason) for r in plan.remove] == [(7, OUTSIDE_HOURS)]
    assert plan.add == {} and pm.get(UK) is not None  # the map row stays for late tags
    tuesday = MON_9_UTC + timedelta(days=1)
    plan = plan_queue_sync(eng.tasks.values(), {"rep-a": []}, pm, tuesday, HOURS)
    assert plan.add == {"rep-a": [UK]} and plan.held == {}


def test_hand_added_entry_of_a_held_lead_is_foreign_not_deleted():
    eng = engine_with(Lead("us", US, "rep-a"))
    queued = {"rep-a": [QueueEntry(9, US, False, MON_9_UTC)]}
    plan = plan_queue_sync(eng.tasks.values(), queued, PhoneMap(), MON_9_UTC, HOURS)
    assert plan.remove == [] and plan.foreign == [("rep-a", 9, US)]


def test_timezone_travels_with_the_task_and_is_learned_later():
    eng = engine_with(Lead("us", US, "rep-a"))
    task = task_of(eng, "us")
    assert task.timezone is None
    later = EngagementEvent(
        "instantly", "r2", "us", "reply", MON_9_UTC + timedelta(hours=1), reply_class="question"
    )
    eng.ingest(later, Lead("us", US, "rep-a", timezone="America/Chicago"))
    assert task.timezone == "America/Chicago"
    assert task_from_doc(task_to_doc(task)).timezone == "America/Chicago"
    old = json.loads(task_to_doc(task))
    del old["timezone"]  # a row written before the field existed
    assert task_from_doc(json.dumps(old)).timezone is None


def test_api_takes_the_zone_and_the_plan_route_reports_held(tmp_path):
    with CallStore(tmp_path / "calls.db") as store:
        client = TestClient(create_app(store, calling_hours=HOURS))
        items = []
        for lead_id, phone, tz in (("uk", UK, None), ("ny", US, "America/New_York")):
            event = {
                "source": "instantly",
                "event_id": f"r-{lead_id}",
                "lead_id": lead_id,
                "kind": "reply",
                "reply_class": "interested",
                "at": MON_9_UTC.isoformat(),
            }
            lead = {"lead_id": lead_id, "phone": phone, "owner_rep": "rep-a", "timezone": tz}
            items.append({"event": event, "lead": lead})
        r = client.post("/v1/calls/events", json={"items": items}).json()
        ny_task = r["decisions"][1]["task"]
        assert ny_task["timezone"] == "America/New_York"
        req = {"as_of": MON_9_UTC.isoformat(), "queues": {"rep-a": []}}
        plan = client.post("/v1/calls/queue/plan", json=req).json()["plan"]
        assert plan["add"] == {"rep-a": [UK]}
        assert plan["held"] == {ny_task["task_id"]: OUTSIDE_HOURS}


def test_cli_reads_the_window_from_env_and_reports_held_counts(tmp_path, capsys):
    base = {
        "CALLS_AIRCALL_API_ID": "id",
        "CALLS_AIRCALL_API_TOKEN": "secret",
        "CALLS_AIRCALL_USER_MAP": json.dumps({"rep-a": 101}),
    }
    assert config_from_env(base).hours is None
    with pytest.raises(ConfigError, match="calling hours"):
        config_from_env({**base, "CALLS_CALLING_HOURS": "always"})
    db = tmp_path / "calls.db"
    with CallStore(db) as store, store.engine() as eng:
        for i, (lead_id, phone) in enumerate((("uk", UK), ("us", US))):
            e = EngagementEvent(
                "instantly", f"r{i}", lead_id, "reply", MON_9_UTC, reply_class="interested"
            )
            eng.ingest(e, Lead(lead_id, phone, "rep-a"))
    with FakeAircallServer() as srv:
        env = {
            **base,
            "CALLS_DB_PATH": str(db),
            "CALLS_AIRCALL_BASE_URL": srv.base_url,
            "CALLS_CALLING_HOURS": "mon-fri 09:00-18:00",
        }
        code = main(["--as-of", MON_9_UTC.isoformat()], env)
        report = json.loads(capsys.readouterr().out)
        assert code == 0 and srv.numbers(101) == [UK]
    assert report["counts"]["held"] == 1
    assert list(report["needs_review"]["held"].values()) == [TIMEZONE_UNKNOWN]
