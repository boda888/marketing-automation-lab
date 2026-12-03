"""Send-cohort funnel: every rate names its numerator, denominator and cohort.

A lead belongs to the cohort of its *first send* (ISO week or month in one IANA timezone),
and every later fact (reply, meeting, deal) is credited to that cohort, however late it
arrives. Rates are therefore "of the leads first mailed in week W, how many ...", never an
event-dated count divided by another week's sends.

Rules:
- reply, positive and meeting rates use **delivered** (sent − hard bounces) as denominator,
  and their numerators count delivered leads only, so a numerator is always a subset of its
  denominator;
- CRM meetings and label meetings are separate rates; there is no "total meetings";
- facts after `as_of` are ignored, so a report is reproducible for a past date;
- a cohort younger than `maturity_days` (cohort end + window > as_of) is marked
  `mature=False`: its rates are still rising and must not be compared with older cohorts;
- a rate with a zero denominator is `None`, never 0.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .leads import LeadRow, LeadTable

GRAINS = ("week", "month")
GROUP_FIELDS = ("segment", "signal", "campaign", "variant")


@dataclass(frozen=True)
class Rate:
    numerator: int
    denominator: int
    numerator_label: str
    denominator_label: str

    @property
    def value(self) -> float | None:
        return None if self.denominator == 0 else self.numerator / self.denominator

    def as_dict(self) -> dict:
        value = self.value
        return {
            "value": None if value is None else round(value, 4),
            "numerator": self.numerator,
            "denominator": self.denominator,
            "numerator_label": self.numerator_label,
            "denominator_label": self.denominator_label,
        }


@dataclass
class FunnelRow:
    cohort: str
    group: dict[str, str]
    mature: bool
    counts: dict[str, int]
    rates: dict[str, Rate]

    def as_dict(self) -> dict:
        return {
            "cohort": self.cohort,
            **self.group,
            "mature": self.mature,
            "counts": dict(self.counts),
            "rates": {k: r.as_dict() for k, r in self.rates.items()},
        }


@dataclass
class Funnel:
    rows: list[FunnelRow]
    as_of: datetime
    tz: str
    grain: str
    not_in_cohort: int = 0  # rows with no send at or before as_of
    anomalies: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "as_of": self.as_of.isoformat(),
            "tz": self.tz,
            "grain": self.grain,
            "cohort_rule": "first send per (lead, campaign)",
            "not_in_cohort": self.not_in_cohort,
            "anomalies": list(self.anomalies),
            "rows": [r.as_dict() for r in self.rows],
        }


def _cohort_start(d: date, grain: str) -> date:
    if grain == "week":
        return d - timedelta(days=d.weekday())
    return d.replace(day=1)


def _next_start(start: date, grain: str) -> date:
    if grain == "week":
        return start + timedelta(days=7)
    return (start.replace(day=28) + timedelta(days=4)).replace(day=1)


def cohort_label(dt: datetime, tz: ZoneInfo, grain: str) -> str:
    local = dt.astimezone(tz).date()
    if grain == "week":
        year, week, _ = local.isocalendar()
        return f"{year}-W{week:02d}"
    return f"{local.year}-{local.month:02d}"


def cohort_end(dt: datetime, tz: ZoneInfo, grain: str) -> datetime:
    """Exclusive end of the cohort containing `dt`, as an aware datetime in `tz`."""
    start = _cohort_start(dt.astimezone(tz).date(), grain)
    return datetime.combine(_next_start(start, grain), time(0), tzinfo=tz)


def _at_or_before(dt: datetime | None, as_of: datetime) -> bool:
    return dt is not None and dt <= as_of


def _counts(rows: Iterable[LeadRow], as_of: datetime) -> dict[str, int]:
    c = dict.fromkeys(
        (
            "sent",
            "hard_bounced",
            "delivered",
            "human_replied",
            "positive",
            "crm_meetings_booked",
            "crm_meetings_held",
            "label_meetings",
            "deals_won",
            "auto_reply_only",
        ),
        0,
    )
    for r in rows:
        c["sent"] += 1
        if _at_or_before(r.hard_bounced_at, as_of):
            c["hard_bounced"] += 1
            continue
        c["delivered"] += 1
        replied = _at_or_before(r.first_human_reply_at, as_of)
        c["human_replied"] += replied
        c["auto_reply_only"] += (not replied) and r.auto_replies > 0
        c["positive"] += _at_or_before(r.positive_at, as_of)
        booked = _at_or_before(r.crm_meeting_booked_at, as_of)
        c["crm_meetings_booked"] += booked
        c["crm_meetings_held"] += booked and _at_or_before(r.crm_meeting_held_at, as_of)
        c["label_meetings"] += _at_or_before(r.label_meeting_at, as_of)
        c["deals_won"] += booked and _at_or_before(r.deal_won_at, as_of)
    return c


def _rates(c: dict[str, int]) -> dict[str, Rate]:
    delivered = "delivered leads (sent - hard bounces)"
    return {
        "hard_bounce_rate": Rate(c["hard_bounced"], c["sent"], "hard-bounced leads", "sent leads"),
        "reply_rate": Rate(
            c["human_replied"], c["delivered"], "leads with a human reply", delivered
        ),
        "positive_rate": Rate(c["positive"], c["delivered"], "leads marked positive", delivered),
        "crm_meeting_rate": Rate(
            c["crm_meetings_booked"], c["delivered"], "leads with a CRM meeting", delivered
        ),
        "label_meeting_rate": Rate(
            c["label_meetings"],
            c["delivered"],
            "leads labelled meeting in the sequencer (claim, not a CRM meeting)",
            delivered,
        ),
        "held_rate": Rate(
            c["crm_meetings_held"],
            c["crm_meetings_booked"],
            "leads with a completed CRM meeting",
            "leads with a CRM meeting",
        ),
        "win_rate": Rate(
            c["deals_won"],
            c["crm_meetings_booked"],
            "leads with a won deal after a CRM meeting",
            "leads with a CRM meeting",
        ),
    }


def funnel(
    table: LeadTable,
    *,
    as_of: datetime,
    by: Sequence[str] = ("segment",),
    tz: str = "UTC",
    grain: str = "week",
    maturity_days: int = 14,
) -> Funnel:
    """Group lead rows by first-send cohort and `by` fields; compute counts and rates."""
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    if grain not in GRAINS:
        raise ValueError(f"grain must be one of {GRAINS}")
    unknown = [f for f in by if f not in GROUP_FIELDS]
    if unknown:
        raise ValueError(f"cannot group by {unknown}; allowed: {GROUP_FIELDS}")
    if maturity_days < 0:
        raise ValueError("maturity_days must be >= 0")
    zone = ZoneInfo(tz)

    groups: dict[tuple, list[LeadRow]] = {}
    ends: dict[str, datetime] = {}
    not_in_cohort = 0
    anomalies: list[str] = []
    for r in table.rows:
        anomalies.extend(f"{r.lead_key} / {r.campaign}: {a}" for a in r.anomalies)
        if not _at_or_before(r.first_sent_at, as_of):
            not_in_cohort += 1
            continue
        label = cohort_label(r.first_sent_at, zone, grain)
        ends[label] = cohort_end(r.first_sent_at, zone, grain)
        key = (label, *(getattr(r, f) for f in by))
        groups.setdefault(key, []).append(r)

    out = []
    for key in sorted(groups):
        label, values = key[0], key[1:]
        c = _counts(groups[key], as_of)
        out.append(
            FunnelRow(
                cohort=label,
                group=dict(zip(by, values, strict=True)),
                mature=ends[label] + timedelta(days=maturity_days) <= as_of,
                counts=c,
                rates=_rates(c),
            )
        )
    return Funnel(
        rows=out,
        as_of=as_of,
        tz=tz,
        grain=grain,
        not_in_cohort=not_in_cohort,
        anomalies=anomalies,
    )
