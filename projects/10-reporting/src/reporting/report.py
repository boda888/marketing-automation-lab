"""One weekly report from raw events: funnel + reconciliations + cost + A/B tests + alerts.

`build_report` is what the API and the n8n workflow call. It never hides a problem in a
number: anything a person must look at before trusting the report is in `alerts`, and
`ok` is false while any alert stands —

- events rejected by validation, or redelivered under the same id with another payload;
- a vendor aggregate that does not match the lab's recount (`mismatch` lines);
- a cost per meeting that could not be computed (`incomplete_spend`, `mixed_currency`, …).

Immature cohorts, unattributed CRM events and A/B warnings are not alerts: they are
reported beside the numbers they qualify.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import __version__
from .abtest import ab_test
from .cost import cost_per_meeting
from .events import EventError, EventLog, parse_time
from .funnel import Funnel, funnel
from .leads import build_lead_table
from .reconcile import VendorAggregate, reconcile


class ReportError(ValueError):
    """A request that cannot produce a report (bad parameter, not bad data)."""


def _date(value: Any, name: str) -> date:
    if not isinstance(value, str):
        raise ReportError(f"{name} must be an ISO date string")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ReportError(f"{name} is not an ISO date: {value!r}") from exc


def _aggregate(raw: Mapping[str, Any]) -> VendorAggregate:
    try:
        return VendorAggregate(
            vendor=str(raw["vendor"]),
            campaign=str(raw["campaign"]),
            attribution=str(raw["attribution"]),
            start=_date(raw["start"], "aggregate start"),
            end=_date(raw["end"], "aggregate end"),
            tz=str(raw.get("tz", "UTC")),
            pulled_at=parse_time(raw.get("pulled_at"), "pulled_at"),
            metrics=dict(raw.get("metrics") or {}),
            reply_counting=str(raw.get("reply_counting", "unknown")),
        )
    except KeyError as exc:
        raise ReportError(f"aggregate is missing {exc.args[0]}") from exc
    except (EventError, ValueError, ZoneInfoNotFoundError) as exc:
        raise ReportError(f"aggregate: {exc}") from exc


def _pct(n: int, d: int) -> str:
    return f"{n}/{d}" + ("" if d == 0 else f" ({100 * n / d:.1f}%)")


def summary_lines(f: Funnel) -> list[str]:
    """Plain-text lines for the latest mature cohort, one per group."""
    mature = [r for r in f.rows if r.mature]
    if not mature:
        return [f"No mature cohort as of {f.as_of.date()} — every cohort is still rising."]
    latest = max(r.cohort for r in mature)
    lines = [f"Cohort {latest} (first sends, {f.tz}), as of {f.as_of.date()}:"]
    for r in (r for r in mature if r.cohort == latest):
        c = r.counts
        group = " ".join(f"{k}={v}" for k, v in r.group.items()) or "all"
        lines.append(
            f"- {group}: delivered {c['delivered']}/{c['sent']}, "
            f"replies {_pct(c['human_replied'], c['delivered'])}, "
            f"CRM meetings {_pct(c['crm_meetings_booked'], c['delivered'])} "
            f"(sequencer labels {c['label_meetings']})"
        )
    return lines


def build_report(
    raw_events: Sequence[Mapping[str, Any]],
    *,
    as_of: str,
    attributes: Mapping[str, Mapping[str, str]] | None = None,
    tz: str = "UTC",
    grain: str = "week",
    by: Sequence[str] = ("segment",),
    maturity_days: int = 14,
    aggregates: Sequence[Mapping[str, Any]] = (),
    tolerance: float = 0.0,
    spend: Mapping[str, Any] | None = None,
    ab_tests: Sequence[Mapping[str, Any]] = (),
) -> dict:
    try:
        as_of_dt = parse_time(as_of, "as_of")
        ZoneInfo(tz)
    except (EventError, ZoneInfoNotFoundError, ValueError) as exc:
        raise ReportError(str(exc)) from exc

    log = EventLog().ingest(list(raw_events))
    known = [e for e in log if e.at <= as_of_dt]
    table = build_lead_table(known, attributes)
    alerts: list[str] = []
    if log.rejected:
        alerts.append(f"{len(log.rejected)} events rejected by validation")
    if log.conflicts:
        alerts.append(f"{len(log.conflicts)} event ids redelivered with a different payload")

    try:
        f = funnel(table, as_of=as_of_dt, by=by, tz=tz, grain=grain, maturity_days=maturity_days)
    except ValueError as exc:
        raise ReportError(str(exc)) from exc

    recons = []
    for raw in aggregates:
        agg = _aggregate(raw)
        try:
            rec = reconcile(known, agg, tolerance=tolerance)
        except ValueError as exc:
            raise ReportError(str(exc)) from exc
        recons.append(rec.as_dict())
        for line in rec.lines:
            if line.status == "mismatch":
                alerts.append(
                    f"{agg.vendor} {agg.campaign} {line.metric}: lab {line.lab_value} "
                    f"vs vendor {line.vendor_value}"
                )

    cost = None
    if spend is not None:
        try:
            res = cost_per_meeting(
                table,
                list(spend.get("lines") or []),
                start=_date(spend.get("start"), "spend start"),
                end=_date(spend.get("end"), "spend end"),
                as_of=as_of_dt,
                tz=tz,
                campaign=spend.get("campaign"),
                maturity_days=maturity_days,
            )
        except ValueError as exc:
            raise ReportError(f"spend: {exc}") from exc
        cost = res.as_dict()
        if res.status != "ok":
            alerts.append(f"cost per meeting not computed: {res.status}")

    tests = []
    for spec in ab_tests:
        try:
            tests.append(
                ab_test(
                    table,
                    as_of=as_of_dt,
                    maturity_days=maturity_days,
                    **{
                        k: spec[k]
                        for k in ("metric", "arms", "control", "campaign", "alpha", "min_per_arm")
                        if k in spec
                    },
                ).as_dict()
            )
        except (TypeError, ValueError) as exc:
            raise ReportError(f"ab_test: {exc}") from exc

    text = summary_lines(f)
    for t in tests:
        for c in t["comparisons"]:
            text.append(f"A/B {t['metric']} {c['control']} vs {c['variant']}: {c['verdict']}")
    if cost is not None and cost["status"] == "ok":
        text.append(
            f"Cost per CRM meeting {cost['window']['start']}..{cost['window']['end']}: "
            f"{cost['cost_per_crm_meeting_booked']} {cost['currency']}"
            + ("" if cost["mature"] else " (window not mature)")
        )
    text.extend(f"ALERT: {a}" for a in alerts)

    return {
        "version": __version__,
        "ok": not alerts,
        "alerts": alerts,
        "text": "\n".join(text),
        "funnel": f.as_dict(),
        "reconciliations": recons,
        "cost": cost,
        "ab_tests": tests,
        "ingest": {
            "events": len(log),
            "after_as_of": len(log) - len(known),
            "duplicates": log.duplicates,
            "conflicts": [f"{a.source}:{a.event_id}" for a, _ in log.conflicts],
            "rejected": [reason for _, reason in log.rejected],
            "unattributed": [f"{e.source}:{e.event_id} ({why})" for e, why in table.unattributed],
        },
    }
