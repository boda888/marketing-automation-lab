"""Raw event validation and dedupe; fictional .example leads only."""

from datetime import UTC, datetime

import pytest
from reporting import (
    EventError,
    EventLog,
    hubspot_meeting_outcome,
    instantly_interest_event,
    normalise_lead_key,
    parse_event,
)


def raw(**extra):
    base = {
        "source": "smartlead",
        "event_id": "e-1",
        "lead_key": "Ana@Northwind-Freight.example",
        "kind": "sent",
        "at": "2026-11-23T09:00:00Z",
        "campaign": "nl-logistics-q4",
    }
    return base | extra


def test_parse_sent_normalises_key_and_time():
    e = parse_event(raw())
    assert e.lead_key == "ana@northwind-freight.example"
    assert e.at == datetime(2026, 11, 23, 9, tzinfo=UTC)
    assert e.key == ("smartlead", "e-1")


@pytest.mark.parametrize(
    "bad",
    [
        {"at": "2026-11-23T09:00:00"},  # naive: day boundary undefined
        {"at": "23/11/2026"},
        {"at": None},
        {"lead_key": "Unknown"},
        {"lead_key": "a@b@c.example"},
        {"kind": "opened"},
        {"source": ""},
        {"event_id": None},
        {"campaign": None},  # a send without a campaign cannot enter a cohort
    ],
)
def test_parse_refuses(bad):
    with pytest.raises(EventError):
        parse_event(raw(**bad))


def test_reply_and_bounce_default_to_unknown_not_human_or_hard():
    reply = parse_event(raw(kind="reply"))
    bounce = parse_event(raw(kind="bounce"))
    assert reply.reply_kind == "unknown"
    assert bounce.bounce_type == "unknown"


def test_meeting_needs_source_and_may_lack_campaign():
    with pytest.raises(EventError):
        parse_event(raw(kind="meeting", campaign=None))
    m = parse_event(raw(kind="meeting", campaign=None, source="hubspot", meeting_source="crm"))
    assert m.campaign is None
    assert m.meeting_outcome == "unknown"


def test_deal_needs_stage():
    with pytest.raises(EventError):
        parse_event(raw(kind="deal", campaign=None))
    assert parse_event(raw(kind="deal", deal_stage="won")).deal_stage == "won"


def test_hubspot_outcomes_null_and_custom_are_unknown_unless_mapped():
    assert hubspot_meeting_outcome("COMPLETED") == "completed"
    assert hubspot_meeting_outcome("no_show") == "no_show"
    assert hubspot_meeting_outcome(None) == "unknown"
    assert hubspot_meeting_outcome("Demo given") == "unknown"
    assert hubspot_meeting_outcome("Demo given", {"Demo given": "completed"}) == "completed"
    with pytest.raises(EventError):
        hubspot_meeting_outcome("Demo given", {"Demo given": "great"})


def test_instantly_interest_status_meeting_is_a_label():
    e = instantly_interest_event(
        event_id="i-9",
        lead_key="ben@harbor-labs.example",
        campaign="us-saas",
        at="2026-11-25T10:00:00+00:00",
        interest_status=2,
    )
    assert (e.kind, e.meeting_source, e.meeting_outcome) == ("meeting", "label", "scheduled")
    positive = instantly_interest_event(
        event_id="i-8",
        lead_key="ben@harbor-labs.example",
        campaign="us-saas",
        at="2026-11-25T09:00:00+00:00",
        interest_status=1,
    )
    assert positive.kind == "positive"
    assert (
        instantly_interest_event(
            event_id="i-7",
            lead_key="ben@harbor-labs.example",
            campaign="us-saas",
            at="2026-11-25T09:00:00+00:00",
            interest_status=0,
        )
        is None
    )


def test_lead_key_rejects_non_strings():
    with pytest.raises(EventError):
        normalise_lead_key(None)


def test_log_dedupes_redelivery_and_keeps_first_on_conflict():
    log = EventLog()
    first = parse_event(raw(kind="reply", reply_kind="human"))
    assert log.add(first) == "added"
    assert log.add(parse_event(raw(kind="reply", reply_kind="human"))) == "duplicate"
    assert log.add(parse_event(raw(kind="reply", reply_kind="auto"))) == "conflict"
    assert len(log) == 1
    assert log.duplicates == 1
    assert list(log)[0] == first
    assert log.conflicts[0][1].reply_kind == "auto"


def test_ingest_keeps_rejected_with_reason():
    log = EventLog().ingest([raw(), raw(event_id="e-2", at="2026-11-23 09:00")])
    assert len(log) == 1
    assert "timezone" in log.rejected[0][1]
