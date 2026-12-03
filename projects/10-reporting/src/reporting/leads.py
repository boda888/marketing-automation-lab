"""Per-lead table: one row per (lead, campaign), built from deduplicated raw events.

Every funnel number is a count of rows, so the same reply reported by a webhook and by a
stats pull (two event ids) is still one replied lead, and an event-dated aggregate can
never be divided by a send count from another week.

Attribution of events without a campaign (CRM meetings and deals): the campaign whose
first send to that lead is the latest one at or before the event (last touch). An event
that precedes every send of the lead is not attributed — it is returned in `unattributed`,
because a meeting booked before outreach is not an outreach result.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

from .events import Event, EventLog, normalise_lead_key

UNKNOWN = "Unknown"
BOOKED_OUTCOMES = frozenset({"scheduled", "completed", "rescheduled", "no_show", "unknown"})


@dataclass
class LeadRow:
    lead_key: str
    campaign: str
    segment: str = UNKNOWN
    signal: str = UNKNOWN
    variant: str = UNKNOWN  # copy variant of the first send (the A/B arm), Unknown if not sent
    first_sent_at: datetime | None = None
    hard_bounced_at: datetime | None = None
    soft_bounces: int = 0
    unknown_bounces: int = 0
    first_human_reply_at: datetime | None = None
    auto_replies: int = 0
    unclassified_replies: int = 0
    positive_at: datetime | None = None
    crm_meeting_booked_at: datetime | None = None
    crm_meeting_held_at: datetime | None = None
    label_meeting_at: datetime | None = None
    deal_won_at: datetime | None = None
    anomalies: list[str] = field(default_factory=list)

    @property
    def sent(self) -> bool:
        return self.first_sent_at is not None

    @property
    def delivered(self) -> bool:
        """Sent and not hard-bounced. Soft / unknown bounces stay delivered (and counted)."""
        return self.sent and self.hard_bounced_at is None


@dataclass
class LeadTable:
    rows: list[LeadRow]
    unattributed: list[tuple[Event, str]]

    def row(self, lead_key: str, campaign: str) -> LeadRow | None:
        for r in self.rows:
            if r.lead_key == lead_key and r.campaign == campaign:
                return r
        return None


def _earliest(current: datetime | None, candidate: datetime) -> datetime:
    return candidate if current is None or candidate < current else current


def _attributes(
    attributes: Mapping[str, Mapping[str, str]] | None,
) -> dict[str, Mapping[str, str]]:
    return {normalise_lead_key(k): v for k, v in (attributes or {}).items()}


def build_lead_table(
    events: EventLog | Iterable[Event],
    attributes: Mapping[str, Mapping[str, str]] | None = None,
) -> LeadTable:
    """Fold events into one row per (lead, campaign).

    `attributes` maps a lead e-mail to `{"segment": ..., "signal": ...}`; a lead without
    one is `Unknown`, never dropped and never guessed.
    """
    ordered = sorted(events, key=lambda e: (e.at, e.source, e.event_id))
    attrs = _attributes(attributes)
    rows: dict[tuple[str, str], LeadRow] = {}

    def row_for(lead_key: str, campaign: str) -> LeadRow:
        key = (lead_key, campaign)
        if key not in rows:
            a = attrs.get(lead_key, {})
            rows[key] = LeadRow(
                lead_key=lead_key,
                campaign=campaign,
                segment=(a.get("segment") or UNKNOWN),
                signal=(a.get("signal") or UNKNOWN),
            )
        return rows[key]

    # Pass 1: first send per (lead, campaign), so attribution sees every send.
    for e in ordered:
        if e.kind == "sent":
            r = row_for(e.lead_key, e.campaign)
            if r.first_sent_at is None or e.at < r.first_sent_at:
                r.first_sent_at = e.at
                r.variant = e.variant or UNKNOWN

    unattributed: list[tuple[Event, str]] = []

    def attribute(e: Event) -> LeadRow | None:
        if e.campaign is not None:
            return row_for(e.lead_key, e.campaign)
        candidates = [
            r
            for (lead, _), r in rows.items()
            if lead == e.lead_key and r.first_sent_at is not None and r.first_sent_at <= e.at
        ]
        if not candidates:
            unattributed.append((e, "no send to this lead at or before the event"))
            return None
        return max(candidates, key=lambda r: (r.first_sent_at, r.campaign))

    # Pass 2: every other fact.
    for e in ordered:
        if e.kind == "sent":
            continue
        r = attribute(e)
        if r is None:
            continue
        if r.first_sent_at is None:
            r.anomalies.append(f"{e.kind} {e.source}:{e.event_id} for a campaign with no send")
        elif e.at < r.first_sent_at:
            r.anomalies.append(f"{e.kind} {e.source}:{e.event_id} before the first send")
            continue
        if e.kind == "bounce":
            if e.bounce_type == "hard":
                r.hard_bounced_at = _earliest(r.hard_bounced_at, e.at)
            elif e.bounce_type == "soft":
                r.soft_bounces += 1
            else:
                r.unknown_bounces += 1
        elif e.kind == "reply":
            if e.reply_kind == "human":
                r.first_human_reply_at = _earliest(r.first_human_reply_at, e.at)
            elif e.reply_kind == "auto":
                r.auto_replies += 1
            else:
                r.unclassified_replies += 1
        elif e.kind == "positive":
            r.positive_at = _earliest(r.positive_at, e.at)
        elif e.kind == "meeting":
            if e.meeting_outcome not in BOOKED_OUTCOMES:
                continue  # canceled: not a booking
            if e.meeting_source == "crm":
                r.crm_meeting_booked_at = _earliest(r.crm_meeting_booked_at, e.at)
                if e.meeting_outcome == "completed":
                    r.crm_meeting_held_at = _earliest(r.crm_meeting_held_at, e.at)
            else:
                r.label_meeting_at = _earliest(r.label_meeting_at, e.at)
        elif e.kind == "deal" and e.deal_stage == "won":
            r.deal_won_at = _earliest(r.deal_won_at, e.at)

    for r in rows.values():
        if r.hard_bounced_at is not None and r.first_human_reply_at is not None:
            r.anomalies.append("human reply from a hard-bounced lead")

    ordered_rows = sorted(rows.values(), key=lambda r: (r.campaign, r.lead_key))
    return LeadTable(rows=ordered_rows, unattributed=unattributed)
