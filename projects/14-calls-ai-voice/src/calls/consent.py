"""Consent to be rung by an AI voice agent: a record with evidence, checked before create.

A human rep decides on the phone; an AI voice agent places the call itself, so whether the
lab may ring this person with a synthetic voice has to be answered by code before the
create request leaves. In the US the FCC's February 2024 declaratory ruling (FCC 24-17)
treats AI-generated voices as "artificial or prerecorded voice" under the TCPA, so such
calls need the called party's prior express consent, and marketing calls prior express
*written* consent (law-firm summaries via search; the ruling text was not opened from the
build environment — not legal advice). Other regions use other bases (e.g. a documented
legitimate-interest assessment); which bases are acceptable is the operator's policy, not a
default the code guesses.

So a `ConsentRecord` is per lead **and number** (consent to be called on one number does
not cover another), names its basis, carries evidence a person can check later (form id,
recording reference, LIA document), when it was captured and from where. A withdrawal is
kept on the record (`withdrawn_at`) so a later re-import of the old opt-in cannot quietly
revive it: only a record captured *after* the withdrawal replaces it.

`consent_block` answers why a call may not be placed, or `None`:

- no record -> `consent_missing` (held: fixed by getting consent, not by retrying);
- withdrawn -> `consent_withdrawn` (skipped);
- recorded for another number -> `consent_other_number`;
- basis not allowed by the policy -> `consent_basis_not_allowed:<basis>`;
- older than the policy's `max_age` -> `consent_stale`; captured after `as_of` ->
  `consent_in_future` (a clock or import error, never trusted).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

BASES = ("express_written", "express", "legitimate_interest")
MAX_EVIDENCE = 500


def _aware(at: datetime | None, name: str) -> None:
    if at is not None and (at.tzinfo is None or at.utcoffset() is None):
        raise ValueError(f"{name} must be timezone-aware")


@dataclass(frozen=True)
class ConsentRecord:
    lead_id: str
    phone: str  # E.164, the number the consent was given for
    basis: str
    evidence: str  # what a person can check: form submission id, recording ref, LIA doc
    captured_at: datetime
    source: str  # where it came from: web form, CRM field, signed order...
    withdrawn_at: datetime | None = None
    withdrawal_evidence: str | None = None

    def __post_init__(self) -> None:
        if not self.lead_id or not self.phone:
            raise ValueError("lead_id and phone required")
        if self.basis not in BASES:
            raise ValueError(f"basis must be one of {BASES}")
        if not self.evidence.strip() or len(self.evidence) > MAX_EVIDENCE:
            raise ValueError(f"evidence required (1..{MAX_EVIDENCE} chars)")
        if not self.source.strip():
            raise ValueError("source required")
        _aware(self.captured_at, "captured_at")
        _aware(self.withdrawn_at, "withdrawn_at")
        if self.withdrawn_at is not None and not (self.withdrawal_evidence or "").strip():
            raise ValueError("a withdrawal needs its own evidence")

    @property
    def withdrawn(self) -> bool:
        return self.withdrawn_at is not None


@dataclass(frozen=True)
class ConsentPolicy:
    """Which bases allow an AI-voice call and how old the evidence may be."""

    allowed_bases: frozenset[str] = field(default_factory=lambda: frozenset({"express_written"}))
    max_age: timedelta | None = None

    def __post_init__(self) -> None:
        if not self.allowed_bases:
            raise ValueError("allowed_bases must not be empty")
        unknown = set(self.allowed_bases) - set(BASES)
        if unknown:
            raise ValueError(f"unknown consent bases: {sorted(unknown)}")
        if self.max_age is not None and self.max_age <= timedelta(0):
            raise ValueError("max_age must be positive")


def consent_block(
    record: ConsentRecord | None, policy: ConsentPolicy, phone: str, as_of: datetime
) -> tuple[str, str] | None:
    """(action, reason) when the lead may not be rung by an AI agent on `phone`, else None.
    `action` is `held` (can be fixed by new consent) or `skipped` (withdrawn)."""
    _aware(as_of, "as_of")
    if record is None:
        return ("held", "consent_missing")
    if record.withdrawn:
        return ("skipped", "consent_withdrawn")
    if record.phone != phone:
        return ("held", "consent_other_number")
    if record.basis not in policy.allowed_bases:
        return ("held", f"consent_basis_not_allowed:{record.basis}")
    if record.captured_at > as_of:
        return ("held", "consent_in_future")
    if policy.max_age is not None and as_of - record.captured_at > policy.max_age:
        return ("held", "consent_stale")
    return None


class ConsentConflict(ValueError):
    """A consent record that would revive a withdrawal or go back in time."""


def merge_consent(current: ConsentRecord | None, incoming: ConsentRecord) -> ConsentRecord:
    """The record to store when `incoming` arrives. A record captured before the current
    one is refused (an old import must not overwrite newer state); after a withdrawal only
    consent captured later than the withdrawal replaces it. Same capture time + same
    content -> unchanged (idempotent re-send)."""
    if incoming.lead_id != (current.lead_id if current else incoming.lead_id):
        raise ValueError("lead_id differs")
    if current is None or current == incoming:
        return incoming
    if current.withdrawn_at is not None and incoming.captured_at <= current.withdrawn_at:
        raise ConsentConflict("consent was withdrawn after this record was captured")
    if incoming.captured_at < current.captured_at:
        raise ConsentConflict("a newer consent record is already stored")
    return incoming


def withdraw(record: ConsentRecord, at: datetime, evidence: str) -> ConsentRecord:
    """The record with the withdrawal kept on it (the first withdrawal wins on re-sends)."""
    _aware(at, "at")
    if record.withdrawn_at is not None:
        return record
    return ConsentRecord(
        lead_id=record.lead_id,
        phone=record.phone,
        basis=record.basis,
        evidence=record.evidence,
        captured_at=record.captured_at,
        source=record.source,
        withdrawn_at=at,
        withdrawal_evidence=evidence,
    )


__all__ = [
    "BASES",
    "ConsentConflict",
    "ConsentPolicy",
    "ConsentRecord",
    "consent_block",
    "merge_consent",
    "withdraw",
]
