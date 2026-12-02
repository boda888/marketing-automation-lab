"""Send-cohort funnel with named denominators; fictional .example leads only."""

import json
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from reporting import EventLog, build_lead_table
from reporting.cli import main
from reporting.funnel import cohort_end, cohort_label, funnel

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
AS_OF = datetime(2026, 12, 2, tzinfo=UTC)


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


def build(raws, attrs=None):
    return build_lead_table(EventLog().ingest(raws), attrs)


def test_late_reply_is_credited_to_its_send_week_not_the_reply_week():
    t = build(
        [
            ev("s1", "sent", "2026-11-10T09:00:00Z", lead(1)),
            ev("s2", "sent", "2026-11-24T09:00:00Z", lead(2)),
            ev("r1", "reply", "2026-11-25T09:00:00Z", lead(1), reply_kind="human"),
        ]
    )
    rows = {r.cohort: r for r in funnel(t, as_of=AS_OF, by=()).rows}
    assert rows["2026-W46"].rates["reply_rate"].value == 1.0
    assert rows["2026-W48"].rates["reply_rate"].value == 0.0


def test_reply_denominator_is_delivered_and_names_itself():
    raws = [ev(f"s{n}", "sent", "2026-11-10T09:00:00Z", lead(n)) for n in range(4)]
    raws += [
        ev("b0", "bounce", "2026-11-10T09:01:00Z", lead(0), bounce_type="hard"),
        ev("r1", "reply", "2026-11-11T09:00:00Z", lead(1), reply_kind="human"),
    ]
    (row,) = funnel(build(raws), as_of=AS_OF, by=()).rows
    rate = row.rates["reply_rate"]
    assert (rate.numerator, rate.denominator) == (1, 3)
    assert "sent - hard bounces" in rate.denominator_label
    assert row.rates["hard_bounce_rate"].as_dict()["value"] == 0.25


def test_crm_and_label_meetings_are_separate_rates():
    raws = [ev(f"s{n}", "sent", "2026-11-10T09:00:00Z", lead(n)) for n in range(2)]
    raws += [
        ev(
            "l0",
            "meeting",
            "2026-11-12T09:00:00Z",
            lead(0),
            source="instantly",
            meeting_source="label",
            meeting_outcome="scheduled",
        ),
        ev(
            "m1",
            "meeting",
            "2026-11-13T09:00:00Z",
            lead(1),
            campaign=None,
            source="hubspot",
            meeting_source="crm",
            meeting_outcome="completed",
        ),
        ev(
            "d1",
            "deal",
            "2026-11-20T09:00:00Z",
            lead(1),
            campaign=None,
            source="hubspot",
            deal_stage="won",
        ),
    ]
    (row,) = funnel(build(raws), as_of=AS_OF, by=()).rows
    assert row.counts["crm_meetings_booked"] == 1
    assert row.counts["label_meetings"] == 1
    assert "claim" in row.rates["label_meeting_rate"].numerator_label
    assert row.rates["win_rate"].value == 1.0
    assert "total_meetings" not in row.counts


def test_facts_after_as_of_are_ignored_and_young_cohorts_are_not_mature():
    raws = [
        ev("s1", "sent", "2026-11-24T09:00:00Z", lead(1)),
        ev("r1", "reply", "2026-12-05T09:00:00Z", lead(1), reply_kind="human"),
        ev("s2", "sent", "2026-12-04T09:00:00Z", lead(2)),
    ]
    f = funnel(build(raws), as_of=AS_OF, by=())
    (row,) = f.rows
    assert row.counts["human_replied"] == 0
    assert row.mature is False
    assert f.not_in_cohort == 1
    later = funnel(build(raws), as_of=datetime(2026, 12, 31, tzinfo=UTC), by=())
    assert [r.mature for r in later.rows] == [True, True]


def test_zero_denominator_is_none_not_zero():
    raws = [
        ev("s1", "sent", "2026-11-10T09:00:00Z", lead(1)),
        ev("b1", "bounce", "2026-11-10T09:01:00Z", lead(1), bounce_type="hard"),
    ]
    (row,) = funnel(build(raws), as_of=AS_OF, by=()).rows
    assert row.rates["reply_rate"].value is None
    assert row.rates["reply_rate"].as_dict()["value"] is None


def test_group_by_segment_and_signal_keeps_unknown():
    raws = [ev(f"s{n}", "sent", "2026-11-10T09:00:00Z", lead(n)) for n in range(3)]
    attrs = {lead(0): {"segment": "smb", "signal": "hiring"}, lead(1): {"segment": "smb"}}
    rows = funnel(build(raws, attrs), as_of=AS_OF, by=("segment", "signal")).rows
    assert [(r.group["segment"], r.group["signal"], r.counts["sent"]) for r in rows] == [
        ("Unknown", "Unknown", 1),
        ("smb", "Unknown", 1),
        ("smb", "hiring", 1),
    ]


def test_cohort_boundary_follows_the_report_timezone():
    # Sunday 23:30 UTC is already Monday in Amsterdam (UTC+1 in November).
    dt = datetime(2026, 11, 22, 23, 30, tzinfo=UTC)
    assert cohort_label(dt, ZoneInfo("UTC"), "week") == "2026-W47"
    assert cohort_label(dt, ZoneInfo("Europe/Amsterdam"), "week") == "2026-W48"
    assert cohort_label(dt, ZoneInfo("UTC"), "month") == "2026-11"
    end = cohort_end(datetime(2026, 12, 15, tzinfo=UTC), ZoneInfo("UTC"), "month")
    assert end == datetime(2027, 1, 1, tzinfo=ZoneInfo("UTC"))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"as_of": datetime(2026, 12, 2)},
        {"as_of": AS_OF, "grain": "day"},
        {"as_of": AS_OF, "by": ("country",)},
        {"as_of": AS_OF, "maturity_days": -1},
    ],
)
def test_bad_arguments(kwargs):
    with pytest.raises(ValueError):
        funnel(build([]), **kwargs)


def test_cli_on_demo_dataset(capsys):
    code = main(
        [
            str(EXAMPLES / "demo-events.jsonl"),
            "--attributes",
            str(EXAMPLES / "demo-leads.json"),
            "--as-of",
            "2026-12-02T00:00:00+00:00",
            "--tz",
            "Europe/Amsterdam",
        ]
    )
    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["ingest"]["duplicates"] == 1
    assert report["ingest"]["unattributed"] == [
        "hubspot:mtg-090 (no send to this lead at or before the event)"
    ]
    rows = {(r["cohort"], r["segment"]): r for r in report["rows"]}
    w46 = rows[("2026-W46", "logistics-50-199")]
    # Webhook + stats pull + redelivery of one reply are still one replied lead; the late
    # reply from the W48 calendar week counts for the W46 send cohort.
    assert w46["counts"]["human_replied"] == 2
    assert w46["rates"]["reply_rate"]["denominator"] == 3
    assert w46["counts"]["deals_won"] == 1
    w48 = rows[("2026-W48", "logistics-50-199")]
    assert w48["mature"] is False
    assert (w48["counts"]["label_meetings"], w48["counts"]["crm_meetings_booked"]) == (1, 0)


def test_cli_exit_code_on_rejected_event(tmp_path, capsys):
    path = tmp_path / "events.jsonl"
    path.write_text(json.dumps(ev("s1", "sent", "2026-11-10 09:00", lead(1))) + "\n")
    assert main([str(path), "--as-of", "2026-12-02T00:00:00Z"]) == 1
    assert "timezone" in json.loads(capsys.readouterr().out)["ingest"]["rejected"][0]
