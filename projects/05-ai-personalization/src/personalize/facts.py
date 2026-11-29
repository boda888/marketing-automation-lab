"""Evidence the model may cite: one fact per signal (03) or enrichment field (04).

A fact is usable only when it says where it came from (a page that shows *this* claim, not a
homepage) and when it was true (event date if known, otherwise when the source was read).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from urllib.parse import urlsplit


class FactKind(StrEnum):
    SIGNAL = "signal"
    ENRICHMENT = "enrichment"


@dataclass(frozen=True)
class Fact:
    id: str
    kind: FactKind
    text: str
    source_url: str | None
    observed_at: datetime | None
    occurred_on: date | None = None

    @property
    def evidence_date(self) -> date | None:
        """The date recency is measured from: the event if stated, else the observation."""
        if self.occurred_on is not None:
            return self.occurred_on
        return self.observed_at.date() if self.observed_at else None


def is_evidence_url(url: str | None) -> bool:
    """Absolute http(s) URL that points below the site root (a homepage proves nothing)."""
    if not url:
        return False
    parts = urlsplit(url.strip())
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return False
    return parts.path.strip("/") != "" or bool(parts.query)
