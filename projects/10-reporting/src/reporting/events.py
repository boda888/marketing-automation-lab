"""Raw outbound events: one validated vocabulary for sequencer, CRM and calendar facts.

A dashboard number is only as good as the events under it, so every event says what it is
(`kind`), which system reported it (`source` + `event_id`), whose it is (`lead_key`, a
normalised e-mail) and when it happened (`at`, timezone-aware). Facts that sequencers and
CRMs report differently are kept apart on purpose:

- a reply is `human`, `auto` or `unknown`; only `human` replies count as replies;
- a bounce is `hard`, `soft` or `unknown`; only `hard` removes a lead from "delivered";
- a meeting comes from a CRM meeting object (`meeting_source="crm"`) or from a sequencer
  label such as Instantly `interest_status` 2 (`meeting_source="label"`) — a label is a claim
  someone made, reported beside CRM meetings, never added to them;
- CRM events (meetings, deals) may carry no campaign: they are attributed to a campaign
  later, by send time (see `leads.build_lead_table`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

KINDS = ("sent", "bounce", "reply", "positive", "meeting", "deal")
REPLY_KINDS = ("human", "auto", "unknown")
BOUNCE_TYPES = ("hard", "soft", "unknown")
MEETING_SOURCES = ("crm", "label")
MEETING_OUTCOMES = ("scheduled", "completed", "rescheduled", "no_show", "canceled", "unknown")
DEAL_STAGES = ("open", "won", "lost")

# HubSpot meeting objects: `hs_meeting_outcome` standard values (portals can add custom
# ones; a custom value read back as null is "unknown", never "scheduled").
HUBSPOT_MEETING_OUTCOMES = {
    "SCHEDULED": "scheduled",
    "COMPLETED": "completed",
    "RESCHEDULED": "rescheduled",
    "NO_SHOW": "no_show",
    "CANCELED": "canceled",
}

# Instantly lead `interest_status` codes (vendor CLI, R7 2026-11-19). Only codes that map to
# a funnel fact are listed; the rest (ooo 0, not_interested -1, wrong_person -2, lost -3)
# are reply classes for project 07, not funnel steps.
INSTANTLY_INTEREST_STATUS = {
    1: ("positive", None),
    2: ("meeting", "scheduled"),
    3: ("meeting", "completed"),
    -4: ("meeting", "no_show"),
}


class EventError(ValueError):
    """A raw event that cannot be trusted as a funnel fact."""


def normalise_lead_key(value: object) -> str:
    """Lower-cased, stripped e-mail; anything that is not one e-mail address is refused."""
    if not isinstance(value, str):
        raise EventError("lead_key must be an e-mail string")
    key = value.strip().lower()
    local, sep, domain = key.partition("@")
    if not sep or not local or "." not in domain or "@" in domain or " " in key:
        raise EventError(f"lead_key is not an e-mail address: {value!r}")
    return key


def parse_time(value: object, name: str = "at") -> datetime:
    """ISO 8601 with an offset (`Z` accepted). Naive times are refused: a day boundary
    without a timezone moves events between cohorts."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise EventError(f"{name} is not ISO 8601: {value!r}") from exc
    else:
        raise EventError(f"{name} is missing")
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise EventError(f"{name} has no timezone offset: {value!r}")
    return dt


@dataclass(frozen=True)
class Event:
    source: str
    event_id: str
    lead_key: str
    kind: str
    at: datetime
    campaign: str | None = None
    reply_kind: str | None = None
    bounce_type: str | None = None
    meeting_source: str | None = None
    meeting_outcome: str | None = None
    deal_stage: str | None = None
    variant: str | None = None  # sequencer copy variant of a send (A/B arm)

    @property
    def key(self) -> tuple[str, str]:
        return (self.source, self.event_id)


def _text(raw: Mapping[str, Any], name: str, *, required: bool = True) -> str | None:
    value = raw.get(name)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise EventError(f"{name} is missing")
        return None
    if not isinstance(value, str | int):
        raise EventError(f"{name} must be a string")
    return str(value).strip()


def _choice(raw: Mapping[str, Any], name: str, allowed: tuple[str, ...], default: str | None):
    value = raw.get(name)
    if value is None or value == "":
        if default is None:
            raise EventError(f"{name} is missing (one of {', '.join(allowed)})")
        return default
    if value not in allowed:
        raise EventError(f"{name}={value!r} is not one of {', '.join(allowed)}")
    return value


def parse_event(raw: Mapping[str, Any]) -> Event:
    """Validate one raw event dict. Unknown kinds and missing provenance are refused."""
    if not isinstance(raw, Mapping):
        raise EventError("event must be an object")
    kind = _choice(raw, "kind", KINDS, None)
    fields: dict[str, Any] = {
        "source": _text(raw, "source"),
        "event_id": _text(raw, "event_id"),
        "lead_key": normalise_lead_key(raw.get("lead_key")),
        "kind": kind,
        "at": parse_time(raw.get("at")),
        "campaign": _text(raw, "campaign", required=kind in {"sent", "bounce", "reply"}),
    }
    if kind == "sent":
        fields["variant"] = _text(raw, "variant", required=False)
    elif kind == "reply":
        fields["reply_kind"] = _choice(raw, "reply_kind", REPLY_KINDS, "unknown")
    elif kind == "bounce":
        fields["bounce_type"] = _choice(raw, "bounce_type", BOUNCE_TYPES, "unknown")
    elif kind == "meeting":
        fields["meeting_source"] = _choice(raw, "meeting_source", MEETING_SOURCES, None)
        fields["meeting_outcome"] = _choice(raw, "meeting_outcome", MEETING_OUTCOMES, "unknown")
    elif kind == "deal":
        fields["deal_stage"] = _choice(raw, "deal_stage", DEAL_STAGES, None)
    return Event(**fields)


def hubspot_meeting_outcome(value: object, custom: Mapping[str, str] | None = None) -> str:
    """Map `hs_meeting_outcome` onto the lab vocabulary.

    `custom` maps a portal's own outcome values (read from the property's options once per
    portal) onto MEETING_OUTCOMES. None, blank and unmapped values are `unknown`.
    """
    if not isinstance(value, str) or not value.strip():
        return "unknown"
    key = value.strip()
    if custom and key in custom:
        mapped = custom[key]
        if mapped not in MEETING_OUTCOMES:
            raise EventError(f"custom outcome {key!r} maps to unknown value {mapped!r}")
        return mapped
    return HUBSPOT_MEETING_OUTCOMES.get(key.upper(), "unknown")


def instantly_interest_event(
    *, event_id: str, lead_key: str, campaign: str | None, at: object, interest_status: int
) -> Event | None:
    """An Instantly `interest_status` change as a funnel event, or None if it is not one.

    A meeting from a label is always `meeting_source="label"`: Instantly counts leads that
    someone tagged, not calendar events.
    """
    mapped = INSTANTLY_INTEREST_STATUS.get(interest_status)
    if mapped is None:
        return None
    kind, outcome = mapped
    raw: dict[str, Any] = {
        "source": "instantly",
        "event_id": event_id,
        "lead_key": lead_key,
        "kind": kind,
        "at": at,
        "campaign": campaign,
    }
    if kind == "meeting":
        raw |= {"meeting_source": "label", "meeting_outcome": outcome}
    return parse_event(raw)


@dataclass
class EventLog:
    """Events deduplicated by (source, event_id).

    A redelivered webhook with the same payload is a `duplicate`; the same id with a
    different payload is a `conflict` — the first version is kept and the conflict is
    reported, never silently overwritten.
    """

    events: dict[tuple[str, str], Event] = field(default_factory=dict)
    duplicates: int = 0
    conflicts: list[tuple[Event, Event]] = field(default_factory=list)
    rejected: list[tuple[Mapping[str, Any], str]] = field(default_factory=list)

    def add(self, event: Event) -> str:
        existing = self.events.get(event.key)
        if existing is None:
            self.events[event.key] = event
            return "added"
        if existing == event:
            self.duplicates += 1
            return "duplicate"
        self.conflicts.append((existing, event))
        return "conflict"

    def ingest(self, raws: list[Mapping[str, Any]]) -> EventLog:
        """Parse and add raw dicts; invalid ones are kept in `rejected` with the reason."""
        for raw in raws:
            try:
                event = parse_event(raw)
            except EventError as exc:
                self.rejected.append((raw, str(exc)))
                continue
            self.add(event)
        return self

    def __iter__(self):
        return iter(sorted(self.events.values(), key=lambda e: (e.at, e.source, e.event_id)))

    def __len__(self) -> int:
        return len(self.events)
