"""Reconciliation against vendor aggregates; fictional .example leads only."""

from datetime import UTC, date, datetime

import pytest
from reporting import EventLog, VendorAggregate, reconcile

PULLED = datetime(2026, 12, 1, 12, tzinfo=UTC)


def ev(event_id, kind, at, lead, campaign="nl", source="smartlead", **extra):
    return {
        "source": source,
        "event_id": event_id,
        "lead_key": lead,
        "kind": kind,
        "at": at,
        "campaign": campaign,
    } | extra


def lead(n):
    return f"lead{n}@freight-{n}.example"


# Week of 2026-11-16: 3 leads mailed, one hard bounce, one human reply in the same week,
# one human reply two weeks later (2026-12-01 morning) and one auto reply.
EVENTS = list(
    EventLog().ingest(
        [
            ev("s0", "sent", "2026-11-16T09:00:00Z", lead(0)),
            ev("s1", "sent", "2026-11-16T09:00:00Z", lead(1)),
            ev("s2", "sent", "2026-11-17T09:00:00Z", lead(2)),
            ev("s1b", "sent", "2026-11-19T09:00:00Z", lead(1)),  # follow-up step
            ev("b0", "bounce", "2026-11-16T09:01:00Z", lead(0), bounce_type="hard"),
            ev("r1", "reply", "2026-11-18T09:00:00Z", lead(1), reply_kind="human"),
            ev("r1a", "reply", "2026-11-18T09:00:01Z", lead(1), reply_kind="auto"),
            ev("r2", "reply", "2026-12-01T08:00:00Z", lead(2), reply_kind="human"),
            ev("r2-late", "reply", "2026-12-01T18:00:00Z", lead(2), reply_kind="human"),
            ev(
                "l1",
                "meeting",
                "2026-11-18T10:00:00Z",
                lead(1),
                meeting_source="label",
                meeting_outcome="scheduled",
            ),
            ev(
                "m1",
                "meeting",
                "2026-11-20T10:00:00Z",
                lead(1),
                campaign=None,
                source="hubspot",
                meeting_source="crm",
                meeting_outcome="scheduled",
            ),
            ev("x9", "sent", "2026-11-16T09:00:00Z", lead(9), campaign="other"),
        ]
    )
)


def agg(**kw):
    base = {
        "vendor": "smartlead",
        "campaign": "nl",
        "attribution": "sent_time",
        "start": date(2026, 11, 16),
        "end": date(2026, 11, 22),
        "tz": "UTC",
        "pulled_at": PULLED,
        "metrics": {"sent": 4, "unique_sent": 3, "bounced": 1, "replies": 2, "label_meetings": 1},
        "reply_counting": "unique_leads",
    }
    return VendorAggregate(**(base | kw))


def lines(result):
    return {x.metric: x for x in result.lines}


def test_sent_time_credits_the_late_reply_to_the_send_week():
    r = reconcile(EVENTS, agg())
    got = lines(r)
    assert r.ok
    assert got["replies"].lab_value == 2  # lead1 in-week + lead2 two weeks later
    assert got["sent"].status == "match" and got["unique_sent"].lab_value == 3
    assert "sent_time" in r.basis


def test_event_date_counts_only_facts_dated_in_the_window():
    r = reconcile(EVENTS, agg(attribution="event_date", metrics={"replies": 1}))
    assert lines(r)["replies"].lab_value == 1
    assert "do not divide" in r.basis


def test_facts_after_pulled_at_are_not_counted():
    r = reconcile(
        EVENTS,
        agg(
            attribution="event_date",
            start=date(2026, 12, 1),
            end=date(2026, 12, 1),
            metrics={"replies": 1},
            reply_counting="messages",
        ),
    )
    assert lines(r)["replies"].lab_value == 1  # the 18:00 reply came after the pull


def test_mismatch_is_reported_and_tolerance_is_explicit():
    r = reconcile(EVENTS, agg(metrics={"sent": 100}))
    assert not r.ok and lines(r)["sent"].delta == -96
    near = reconcile(EVENTS, agg(metrics={"sent": 100}), tolerance=0.97)
    assert lines(near)["sent"].status == "within_tolerance"


def test_unknown_reply_counting_is_not_comparable_and_shows_both_readings():
    r = reconcile(EVENTS, agg(reply_counting="unknown"))
    line = lines(r)["replies"]
    assert line.status == "not_comparable" and line.lab_value is None
    assert "2 leads with a human reply" in line.note and "3 reply messages" in line.note
    assert r.ok


def test_message_counting_includes_auto_replies_up_to_pulled_at():
    r = reconcile(EVENTS, agg(reply_counting="messages", metrics={"replies": 3}))
    assert lines(r)["replies"].status == "match"


def test_crm_meetings_are_info_beside_label_meetings():
    got = lines(reconcile(EVENTS, agg()))
    assert got["label_meetings"].status == "match"
    assert (got["crm_meetings"].status, got["crm_meetings"].lab_value) == ("info", 1)
    assert got["crm_meetings"].vendor_value is None


def test_report_timezone_moves_events_across_the_window_edge():
    # 2026-11-22T23:30Z is Monday 2026-11-23 in Amsterdam: outside a Nov 16-22 window there.
    events = list(EventLog().ingest([ev("s", "sent", "2026-11-22T23:30:00Z", lead(1))]))
    utc = reconcile(events, agg(metrics={"sent": 1}))
    ams = reconcile(events, agg(metrics={"sent": 1}, tz="Europe/Amsterdam"))
    assert lines(utc)["sent"].status == "match"
    assert lines(ams)["sent"].lab_value == 0


def test_as_dict_names_vendor_attribution_and_window():
    d = reconcile(EVENTS, agg()).as_dict()
    assert d["attribution"] == "sent_time"
    assert d["window"] == "2026-11-16..2026-11-22 (UTC)"
    assert {line["metric"] for line in d["lines"]} >= {"sent", "replies", "crm_meetings"}


@pytest.mark.parametrize(
    "kw",
    [
        {"vendor": "instantly", "attribution": "sent_time"},  # Instantly is event-dated only
        {"attribution": "reply_date"},
        {"reply_counting": "threads"},
        {"end": date(2026, 11, 1)},
        {"pulled_at": datetime(2026, 12, 1)},
        {"tz": "Mars/Olympus"},
        {"metrics": {"opens": 3}},
        {"metrics": {"sent": -1}},
        {"metrics": {"sent": True}},
    ],
)
def test_aggregate_validation(kw):
    with pytest.raises(Exception):  # noqa: B017 - ValueError or ZoneInfoNotFoundError
        agg(**kw)


def test_instantly_event_date_is_accepted_and_tolerance_range_checked():
    a = agg(vendor="instantly", attribution="event_date")
    assert a.vendor == "instantly"
    with pytest.raises(ValueError):
        reconcile(EVENTS, a, tolerance=1.5)
