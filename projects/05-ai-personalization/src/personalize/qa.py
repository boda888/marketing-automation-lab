"""Deterministic QA on the line itself: length, banned phrases, links, geography.

Geography comes from one explicit campaign field. The record must echo it, and the line may
not name any other geography from the campaign's watch list (e.g. the company's HQ country
or the contact's city) — the failure where copy named the wrong country.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .schema import FirstLineRecord, LineStatus

_URL = re.compile(r"(https?://|www\.)\S+|\b[a-z0-9-]+\.(com|io|ai|co|net|org|example)\b", re.I)
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")


@dataclass(frozen=True)
class Campaign:
    id: str
    campaign_geography: str
    segment_line: str
    max_words: int = 30
    max_age_days: int = 180
    banned_phrases: tuple[str, ...] = (
        "i hope this finds you well",
        "i came across",
        "quick question",
        "game-changer",
        "synergy",
    )
    # Geographies that must not appear unless they are the campaign's own.
    other_geographies: tuple[str, ...] = field(default=())


@dataclass(frozen=True)
class QaResult:
    ok: bool
    reasons: tuple[str, ...]


def _contains_phrase(text: str, phrase: str) -> bool:
    pattern = r"(?<!\w)" + r"\s+".join(map(re.escape, phrase.split())) + r"(?!\w)"
    return re.search(pattern, text, re.I) is not None


def qa_check(record: FirstLineRecord, campaign: Campaign) -> QaResult:
    reasons: list[str] = []
    if record.campaign_geography.casefold() != campaign.campaign_geography.casefold():
        reasons.append(f"geography_mismatch:{record.campaign_geography or '<empty>'}")
    if record.status is LineStatus.NO_HOOK_FOUND:
        return QaResult(not reasons, tuple(reasons))

    line = record.line
    words = len(line.split())
    if words > campaign.max_words:
        reasons.append(f"too_long:{words}>{campaign.max_words}")
    reasons.extend(f"banned:{p}" for p in campaign.banned_phrases if _contains_phrase(line, p))
    if _EMAIL.search(line):
        reasons.append("email_address")
    elif _URL.search(line):
        reasons.append("link")
    own = campaign.campaign_geography.casefold()
    for geo in campaign.other_geographies:
        if geo.casefold() != own and _contains_phrase(line, geo):
            reasons.append(f"other_geography:{geo}")
    if "{{" in line or "}}" in line:
        reasons.append("unfilled_placeholder")
    return QaResult(not reasons, tuple(reasons))
