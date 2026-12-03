"""Cost per meeting: periods, sources, one currency, CRM meetings only; .example data."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from reporting import EventLog, build_lead_table
from reporting.cost import SpendError, cost_per_meeting, parse_spend_line

AS_OF = datetime(2026, 12, 31, tzinfo=UTC)
NOV = {"start": date(2026, 11, 1), "end": date(2026, 11, 30)}


def ev(eid, kind, at, lead, campaign="nl", **extra):
    return {
        "source": "smartlead" if campaign else "hubspot",
        "event_id": eid,
        "lead_key": lead,
        "kind": kind,
        "at": at,
        "campaign": campaign,
    } | extra


def crm_meeting(eid, at, lead, outcome="scheduled"):
    return ev(
        eid, "meeting", at, lead, campaign=None, meeting_source="crm", meeting_outcome=outcome
    )


def demo_table():
    raws = [
        ev("s1", "sent", "2026-11-03T09:00:00Z", "a@north.example"),
        ev("s2", "sent", "2026-11-04T09:00:00Z", "b@south.example"),
        ev("s3", "sent", "2026-11-05T09:00:00Z", "c@east.example", campaign="de"),
        ev("s4", "sent", "2026-10-20T09:00:00Z", "d@west.example"),  # October cohort
        ev("s5", "sent", "2026-11-06T09:00:00Z", "e@bounce.example"),
        ev("b5", "bounce", "2026-11-06T09:01:00Z", "e@bounce.example", bounce_type="hard"),
        crm_meeting("m1", "2026-11-20T10:00:00Z", "a@north.example", "completed"),
        crm_meeting("m2", "2026-12-08T10:00:00Z", "c@east.example"),  # late, same cohort
        crm_meeting("m4", "2026-11-10T10:00:00Z", "d@west.example"),  # October cohort
        ev("l2", "meeting", "2026-11-12T10:00:00Z", "b@south.example", meeting_source="label"),
    ]
    return build_lead_table(EventLog().ingest(raws))


def line(**over):
    base = {
        "source": "invoice INV-1001 (billing export)",
        "item": "sequencer plan",
        "amount": "390.00",
        "currency": "eur",
        "start": "2026-11-01",
        "end": "2026-11-30",
    }
    return {k: v for k, v in (base | over).items() if v is not None}


def test_cost_per_crm_meeting_of_the_send_cohort():
    res = cost_per_meeting(
        demo_table(), [line(), line(item="data credits", amount=210)], as_of=AS_OF, **NOV
    )
    assert res.status == "ok"
    assert res.spend == Decimal("600.00") and res.currency == "EUR"
    # a and c (late meeting still credited to its November cohort); d is October's
    assert (res.crm_meetings_booked, res.crm_meetings_held) == (2, 1)
    assert res.per_booked == Decimal("300.00") and res.per_held == Decimal("600.00")
    assert res.label_meetings == 1
    assert any("labels claim 1" in w for w in res.warnings)
    out = res.as_dict()
    assert out["cost_per_crm_meeting_booked"] == "300.00"
    assert "first sent in the window" in out["denominator_label"]
    assert out["mature"] is True


def test_a_line_without_period_or_source_blocks_the_number():
    res = cost_per_meeting(
        demo_table(), [line(), line(item="freelancer", start=None)], as_of=AS_OF, **NOV
    )
    assert res.status == "incomplete_spend"
    assert res.per_booked is None
    assert "without a period" in res.refused[0][1]
    res = cost_per_meeting(demo_table(), [line(source=" ")], as_of=AS_OF, **NOV)
    assert res.status == "incomplete_spend" and "source is missing" in res.refused[0][1]


def test_a_line_straddling_the_window_is_refused_not_prorated():
    annual = line(item="enrichment licence", amount=2400, start="2026-01-01", end="2026-12-31")
    res = cost_per_meeting(demo_table(), [line(), annual], as_of=AS_OF, **NOV)
    assert res.status == "incomplete_spend"
    assert "straddles" in res.refused[0][1]


def test_lines_outside_the_window_are_excluded_and_listed():
    october = line(start="2026-10-01", end="2026-10-31")
    res = cost_per_meeting(demo_table(), [line(), october], as_of=AS_OF, **NOV)
    assert res.status == "ok" and res.spend == Decimal("390.00")
    assert res.excluded[0][1] == "outside the window"


def test_mixed_currency_gives_no_value():
    res = cost_per_meeting(demo_table(), [line(), line(currency="USD")], as_of=AS_OF, **NOV)
    assert res.status == "mixed_currency"
    assert res.spend is None and res.per_booked is None


def test_zero_meetings_is_none_not_zero_or_infinity():
    res = cost_per_meeting(
        demo_table(),
        [line(start="2026-11-04", end="2026-11-04")],
        as_of=AS_OF,
        start=date(2026, 11, 4),
        end=date(2026, 11, 4),
    )
    assert res.status == "no_meetings" and res.per_booked is None
    assert res.label_meetings == 1
    res = cost_per_meeting(demo_table(), [], as_of=AS_OF, **NOV)
    assert res.status == "no_spend"


def test_single_campaign_excludes_shared_and_other_campaign_lines():
    lines = [
        line(campaign="nl", amount=100),
        line(campaign="de", amount=50),
        line(item="CRM seat", amount=80),
    ]
    res = cost_per_meeting(demo_table(), lines, as_of=AS_OF, campaign="nl", **NOV)
    assert res.status == "ok" and res.spend == Decimal("100")
    assert res.crm_meetings_booked == 1  # a only; c is in "de"
    reasons = sorted(why for _, why in res.excluded)
    assert reasons == ["belongs to campaign de", "shared cost, no allocation rule for one campaign"]
    assert any("direct campaign cost only" in w for w in res.warnings)


def test_hard_bounced_leads_are_not_in_the_denominator_and_young_windows_are_immature():
    as_of = datetime(2026, 12, 5, tzinfo=UTC)
    res = cost_per_meeting(demo_table(), [line()], as_of=as_of, **NOV)
    assert res.delivered == 3  # a, b, c; e hard-bounced
    assert res.crm_meetings_booked == 1  # c's meeting on 12-08 is after as_of
    assert res.mature is False


@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"amount": "-5"}, ">= 0"),
        ({"amount": "NaN"}, "finite"),
        ({"amount": "ten"}, "not a number"),
        ({"amount": True}, "not a number"),
        ({"currency": "euro"}, "three-letter"),
        ({"end": "2026-10-01"}, "before start"),
        ({"start": "01/11/2026"}, "ISO date"),
        ({"item": ""}, "item"),
        ({"campaign": ""}, "campaign"),
    ],
)
def test_bad_spend_lines_are_refused_with_a_reason(over, message):
    with pytest.raises(SpendError, match=message):
        parse_spend_line(line(**over) | over)


def test_bad_arguments():
    with pytest.raises(ValueError, match="timezone"):
        cost_per_meeting(demo_table(), [], as_of=datetime(2026, 12, 1), **NOV)
    with pytest.raises(ValueError, match="before start"):
        cost_per_meeting(
            demo_table(), [], as_of=AS_OF, start=date(2026, 11, 2), end=date(2026, 11, 1)
        )
