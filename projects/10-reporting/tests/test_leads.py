"""Per-lead table: one row per (lead, campaign); fictional .example leads only."""

from reporting import UNKNOWN, EventLog, build_lead_table

ANA = "ana@northwind-freight.example"
BEN = "ben@harbor-labs.example"
NL = "nl-logistics-q4"
DE = "de-logistics-q4"


def ev(event_id, kind, at, lead=ANA, campaign=NL, source="smartlead", **extra):
    return {
        "source": source,
        "event_id": event_id,
        "lead_key": lead,
        "kind": kind,
        "at": at,
        "campaign": campaign,
    } | extra


def table(raws, attributes=None):
    log = EventLog().ingest(raws)
    assert not log.rejected, log.rejected
    return build_lead_table(log, attributes)


def test_same_reply_from_webhook_and_stats_pull_is_one_replied_lead():
    t = table(
        [
            ev("s1", "sent", "2026-11-23T09:00:00Z"),
            ev("s2", "sent", "2026-11-26T09:00:00Z"),  # follow-up step
            ev("r-hook", "reply", "2026-11-26T10:00:00Z", reply_kind="human"),
            ev("r-pull", "reply", "2026-11-26T10:00:05Z", reply_kind="human", source="pull"),
        ]
    )
    (row,) = t.rows
    assert row.first_sent_at.day == 23
    assert row.first_human_reply_at.isoformat() == "2026-11-26T10:00:00+00:00"


def test_auto_and_unclassified_replies_are_not_replies():
    t = table(
        [
            ev("s1", "sent", "2026-11-23T09:00:00Z"),
            ev("r1", "reply", "2026-11-23T09:05:00Z", reply_kind="auto"),
            ev("r2", "reply", "2026-11-24T09:05:00Z"),
        ]
    )
    (row,) = t.rows
    assert row.first_human_reply_at is None
    assert (row.auto_replies, row.unclassified_replies) == (1, 1)


def test_only_hard_bounce_removes_from_delivered():
    t = table(
        [
            ev("s1", "sent", "2026-11-23T09:00:00Z"),
            ev("b1", "bounce", "2026-11-23T09:01:00Z", bounce_type="soft"),
            ev("s2", "sent", "2026-11-23T09:00:00Z", lead=BEN),
            ev("b2", "bounce", "2026-11-23T09:01:00Z", lead=BEN, bounce_type="hard"),
        ]
    )
    ana, ben = sorted(t.rows, key=lambda r: r.lead_key)
    assert ana.delivered and ana.soft_bounces == 1
    assert not ben.delivered


def test_crm_meeting_without_campaign_goes_to_latest_prior_send():
    t = table(
        [
            ev("s1", "sent", "2026-11-02T09:00:00Z", campaign=DE),
            ev("s2", "sent", "2026-11-16T09:00:00Z", campaign=NL),
            ev(
                "m1",
                "meeting",
                "2026-11-20T15:00:00Z",
                campaign=None,
                source="hubspot",
                meeting_source="crm",
                meeting_outcome="scheduled",
            ),
        ]
    )
    assert t.row(ANA, NL).crm_meeting_booked_at is not None
    assert t.row(ANA, DE).crm_meeting_booked_at is None


def test_meeting_before_any_send_is_unattributed_not_counted():
    t = table(
        [
            ev(
                "m1",
                "meeting",
                "2026-11-01T15:00:00Z",
                campaign=None,
                source="hubspot",
                meeting_source="crm",
            ),
            ev("s1", "sent", "2026-11-02T09:00:00Z"),
        ]
    )
    assert t.row(ANA, NL).crm_meeting_booked_at is None
    assert t.unattributed and t.unattributed[0][0].event_id == "m1"


def test_label_meeting_kept_apart_from_crm_meeting_and_canceled_is_not_booked():
    t = table(
        [
            ev("s1", "sent", "2026-11-02T09:00:00Z"),
            ev(
                "l1",
                "meeting",
                "2026-11-05T09:00:00Z",
                source="instantly",
                meeting_source="label",
                meeting_outcome="scheduled",
            ),
            ev(
                "m1",
                "meeting",
                "2026-11-06T09:00:00Z",
                campaign=None,
                source="hubspot",
                meeting_source="crm",
                meeting_outcome="canceled",
            ),
        ]
    )
    row = t.row(ANA, NL)
    assert row.label_meeting_at is not None
    assert row.crm_meeting_booked_at is None


def test_held_meeting_and_won_deal():
    t = table(
        [
            ev("s1", "sent", "2026-11-02T09:00:00Z"),
            ev(
                "m1",
                "meeting",
                "2026-11-06T09:00:00Z",
                campaign=None,
                source="hubspot",
                meeting_source="crm",
                meeting_outcome="completed",
            ),
            ev(
                "d1",
                "deal",
                "2026-11-28T09:00:00Z",
                campaign=None,
                source="hubspot",
                deal_stage="won",
            ),
        ]
    )
    row = t.row(ANA, NL)
    assert row.crm_meeting_booked_at == row.crm_meeting_held_at
    assert row.deal_won_at is not None


def test_events_out_of_order_are_flagged():
    t = table(
        [
            ev("r1", "reply", "2026-11-01T09:00:00Z", reply_kind="human"),
            ev("s1", "sent", "2026-11-02T09:00:00Z"),
            ev("r2", "reply", "2026-11-03T09:00:00Z", lead=BEN, reply_kind="human"),
        ]
    )
    ana = t.row(ANA, NL)
    assert ana.first_human_reply_at is None
    assert "before the first send" in ana.anomalies[0]
    ben = t.row(BEN, NL)
    assert not ben.sent and "no send" in ben.anomalies[0]


def test_reply_from_hard_bounced_lead_is_flagged():
    t = table(
        [
            ev("s1", "sent", "2026-11-02T09:00:00Z"),
            ev("b1", "bounce", "2026-11-02T09:01:00Z", bounce_type="hard"),
            ev("r1", "reply", "2026-11-03T09:00:00Z", reply_kind="human"),
        ]
    )
    assert "hard-bounced" in t.row(ANA, NL).anomalies[-1]


def test_segment_and_signal_unknown_when_missing():
    t = table(
        [
            ev("s1", "sent", "2026-11-02T09:00:00Z"),
            ev("s2", "sent", "2026-11-02T09:00:00Z", lead=BEN),
        ],
        {"ANA@northwind-freight.example": {"segment": "logistics-50-199", "signal": "hiring"}},
    )
    assert (t.row(ANA, NL).segment, t.row(ANA, NL).signal) == ("logistics-50-199", "hiring")
    assert (t.row(BEN, NL).segment, t.row(BEN, NL).signal) == (UNKNOWN, UNKNOWN)
