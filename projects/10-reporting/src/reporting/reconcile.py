"""Reconcile the lab's raw-event counts with a sequencer's own aggregate.

Vendor dashboards are a check on the event pipeline, not the report. A check is only
meaningful when both sides count the same thing, so every aggregate states:

- `attribution`: `event_date` (each metric on the day it happened — Smartlead's default
  analytics routes, all of Instantly's analytics) or `sent_time` (every metric on the day the
  email went out — Smartlead's `…-by-sent-time` routes). Instantly has no sent-time variant,
  so an Instantly aggregate that claims one is refused;
- the window `[start, end]` (inclusive local dates) in the IANA `tz` that was passed to the
  vendor — a different timezone moves events across day boundaries;
- `pulled_at`: facts after it cannot be in the vendor number and are ignored here too;
- `reply_counting`: `unique_leads`, `messages` or `unknown`. When unknown (Smartlead's
  `reply_count` does not say), the reply line is `not_comparable` and both lab readings are
  shown instead of a false match or mismatch.

CRM meetings are shown next to the vendor's label meetings as `info`: they are different
facts (record vs claim), so a gap between them is reported, never "reconciled away".
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .events import Event
from .leads import build_lead_table

ATTRIBUTIONS = ("event_date", "sent_time")
VENDOR_ATTRIBUTIONS = {"smartlead": ("event_date", "sent_time"), "instantly": ("event_date",)}
REPLY_COUNTING = ("unique_leads", "messages", "unknown")
METRICS = ("sent", "unique_sent", "bounced", "replies", "label_meetings")


@dataclass(frozen=True)
class VendorAggregate:
    vendor: str
    campaign: str
    attribution: str
    start: date
    end: date
    tz: str
    pulled_at: datetime
    metrics: Mapping[str, int]
    reply_counting: str = "unknown"

    def __post_init__(self) -> None:
        if self.attribution not in ATTRIBUTIONS:
            raise ValueError(f"attribution must be one of {ATTRIBUTIONS}")
        allowed = VENDOR_ATTRIBUTIONS.get(self.vendor.lower(), ATTRIBUTIONS)
        if self.attribution not in allowed:
            raise ValueError(
                f"{self.vendor} analytics are {'/'.join(allowed)} only; "
                f"an aggregate with attribution={self.attribution!r} cannot be from it"
            )
        if self.reply_counting not in REPLY_COUNTING:
            raise ValueError(f"reply_counting must be one of {REPLY_COUNTING}")
        if self.end < self.start:
            raise ValueError("end is before start")
        if self.pulled_at.tzinfo is None:
            raise ValueError("pulled_at must be timezone-aware")
        ZoneInfo(self.tz)  # raises on an unknown zone
        unknown = set(self.metrics) - set(METRICS)
        if unknown:
            raise ValueError(f"unknown metrics {sorted(unknown)}; allowed: {METRICS}")
        for k, v in self.metrics.items():
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError(f"metric {k} must be a non-negative int, got {v!r}")


@dataclass(frozen=True)
class ReconLine:
    metric: str
    vendor_value: int | None
    lab_value: int | None
    status: str  # match / within_tolerance / mismatch / not_comparable / info
    note: str

    @property
    def delta(self) -> int | None:
        if self.vendor_value is None or self.lab_value is None:
            return None
        return self.lab_value - self.vendor_value


@dataclass
class Reconciliation:
    aggregate: VendorAggregate
    basis: str
    lines: list[ReconLine] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(line.status != "mismatch" for line in self.lines)

    def as_dict(self) -> dict:
        a = self.aggregate
        return {
            "vendor": a.vendor,
            "campaign": a.campaign,
            "attribution": a.attribution,
            "window": f"{a.start.isoformat()}..{a.end.isoformat()} ({a.tz})",
            "pulled_at": a.pulled_at.isoformat(),
            "basis": self.basis,
            "ok": self.ok,
            "lines": [
                {
                    "metric": x.metric,
                    "vendor": x.vendor_value,
                    "lab": x.lab_value,
                    "delta": x.delta,
                    "status": x.status,
                    "note": x.note,
                }
                for x in self.lines
            ],
        }


def _status(vendor: int, lab: int, tolerance: float) -> str:
    if vendor == lab:
        return "match"
    allowed = math.floor(tolerance * max(vendor, lab))
    return "within_tolerance" if abs(lab - vendor) <= allowed else "mismatch"


def reconcile(
    events: Iterable[Event], aggregate: VendorAggregate, *, tolerance: float = 0.0
) -> Reconciliation:
    """Recount the aggregate's metrics from raw events under the vendor's own attribution.

    `tolerance` is a fraction of the larger value (0.02 = 2 %) that counts as
    `within_tolerance`; the default 0 makes every difference visible.
    """
    if not 0 <= tolerance < 1:
        raise ValueError("tolerance must be in [0, 1)")
    a = aggregate
    zone = ZoneInfo(a.tz)

    def in_window(dt: datetime | None) -> bool:
        return (
            dt is not None and dt <= a.pulled_at and a.start <= dt.astimezone(zone).date() <= a.end
        )

    known = [e for e in events if e.at <= a.pulled_at]
    table = build_lead_table(known)
    rows = [r for r in table.rows if r.campaign == a.campaign]
    camp = [e for e in known if e.campaign == a.campaign]

    sends = [e for e in camp if e.kind == "sent" and in_window(e.at)]
    lab: dict[str, int] = {"sent": len(sends), "unique_sent": len({e.lead_key for e in sends})}

    if a.attribution == "event_date":
        basis = (
            f"event_date: each fact counted on its own local date in {a.tz}; these numbers are "
            "workload, not rates — do not divide replies by sends"
        )
        bounced = {e.lead_key for e in camp if e.kind == "bounce" and in_window(e.at)}
        replies = [e for e in camp if e.kind == "reply" and in_window(e.at)]
        human = {e.lead_key for e in replies if e.reply_kind == "human"}
        labels = {
            e.lead_key
            for e in camp
            if e.kind == "meeting"
            and e.meeting_source == "label"
            and e.meeting_outcome != "canceled"
            and in_window(e.at)
        }
        crm = sum(in_window(r.crm_meeting_booked_at) for r in rows)
        lab |= {"bounced": len(bounced), "label_meetings": len(labels)}
        reply_leads, reply_messages = len(human), len(replies)
    else:
        basis = (
            f"sent_time: leads whose first send to {a.campaign} fell in the window ({a.tz}); "
            f"every later fact up to pulled_at is credited to that send"
        )
        cohort = [r for r in rows if in_window(r.first_sent_at)]
        cohort_keys = {r.lead_key for r in cohort}
        lab |= {
            "bounced": len({e.lead_key for e in camp if e.kind == "bounce"} & cohort_keys),
            "label_meetings": sum(r.label_meeting_at is not None for r in cohort),
        }
        reply_leads = sum(r.first_human_reply_at is not None for r in cohort)
        reply_messages = sum(1 for e in camp if e.kind == "reply" and e.lead_key in cohort_keys)
        crm = sum(r.crm_meeting_booked_at is not None for r in cohort)

    if a.reply_counting == "unique_leads":
        lab["replies"] = reply_leads
    elif a.reply_counting == "messages":
        lab["replies"] = reply_messages

    notes = {
        "sent": "messages sent (every step)",
        "unique_sent": "distinct leads sent to",
        "bounced": "distinct leads with a bounce of any type (delivered in the funnel only "
        "excludes hard bounces)",
        "replies": "distinct leads with a human reply"
        if a.reply_counting == "unique_leads"
        else "reply messages of any kind (human, auto, unclassified)",
        "label_meetings": "leads labelled meeting in the sequencer (a claim)",
    }
    out = Reconciliation(aggregate=a, basis=basis)
    for metric in METRICS:
        if metric not in a.metrics:
            continue
        vendor_value = a.metrics[metric]
        if metric == "replies" and a.reply_counting == "unknown":
            out.lines.append(
                ReconLine(
                    metric,
                    vendor_value,
                    None,
                    "not_comparable",
                    f"vendor does not say how replies are counted; lab has {reply_leads} "
                    f"leads with a human reply and {reply_messages} reply messages of any kind",
                )
            )
            continue
        out.lines.append(
            ReconLine(
                metric,
                vendor_value,
                lab[metric],
                _status(vendor_value, lab[metric], tolerance),
                notes[metric],
            )
        )
    out.lines.append(
        ReconLine(
            "crm_meetings",
            None,
            crm,
            "info",
            "CRM meeting objects attributed to this campaign (the record); not comparable "
            "with label_meetings (the sequencer's claim)",
        )
    )
    return out
