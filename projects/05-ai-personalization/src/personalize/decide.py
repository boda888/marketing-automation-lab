"""One model answer -> what the sequencer receives.

- ``line``: schema-valid, every citation real / sourced / fresh, QA clean -> the model's line.
- ``segment``: the model found no hook, or its citations do not hold -> the campaign's
  segment line. No evidence never becomes an invented hook.
- ``review``: the answer is unusable (refusal, truncation, broken JSON) or the copy breaks a
  QA rule -> nothing is sent until a person looks. A QA failure is not quietly replaced by
  the segment line: it usually means the prompt or the campaign config is wrong for every
  row, and silent fallback would hide that.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from .facts import Fact
from .guard import citation_guard
from .qa import Campaign, qa_check
from .schema import FirstLineRecord, LineStatus, ParseError, parse_output


class Outcome(StrEnum):
    LINE = "line"
    SEGMENT = "segment"
    REVIEW = "review"


@dataclass(frozen=True)
class Decision:
    outcome: Outcome
    first_line: str | None
    cited_fact_ids: tuple[str, ...]
    reasons: tuple[str, ...]


def decide(
    text: str,
    stop_reason: str | None,
    facts: Iterable[Fact],
    campaign: Campaign,
    *,
    today: date,
) -> Decision:
    parsed = parse_output(text, stop_reason)
    if isinstance(parsed, ParseError):
        reason = f"{parsed.reason}:{parsed.detail}" if parsed.detail else parsed.reason
        return Decision(Outcome.REVIEW, None, (), (reason,))
    record: FirstLineRecord = parsed

    qa = qa_check(record, campaign)
    if not qa.ok:
        return Decision(Outcome.REVIEW, None, record.cited_fact_ids, qa.reasons)
    if record.status is LineStatus.NO_HOOK_FOUND:
        return Decision(Outcome.SEGMENT, campaign.segment_line, (), ("no_hook_found",))

    guard = citation_guard(record, facts, today=today, max_age_days=campaign.max_age_days)
    if not guard.ok:
        return Decision(Outcome.SEGMENT, campaign.segment_line, (), guard.reasons)
    return Decision(Outcome.LINE, record.line, record.cited_fact_ids, ())
