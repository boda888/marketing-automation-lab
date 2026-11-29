"""Citation guard: a line ships only if every fact it cites is real, sourced and fresh.

The guard does not read the line's meaning (that is the reviewer's job, later); it makes the
structural lies impossible: citing nothing, citing an id that was never given, citing a fact
with no evidence URL or no date, or citing something older than the campaign allows.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date

from .facts import Fact, is_evidence_url
from .schema import FirstLineRecord, LineStatus


@dataclass(frozen=True)
class GuardResult:
    ok: bool
    reasons: tuple[str, ...]


def citation_guard(
    record: FirstLineRecord,
    facts: Mapping[str, Fact] | Iterable[Fact],
    *,
    today: date,
    max_age_days: int,
) -> GuardResult:
    if record.status is LineStatus.NO_HOOK_FOUND:
        return GuardResult(True, ())
    by_id = facts if isinstance(facts, Mapping) else {f.id: f for f in facts}
    reasons: list[str] = []
    if not record.cited_fact_ids:
        reasons.append("no_citation")
    for fid in record.cited_fact_ids:
        fact = by_id.get(fid)
        if fact is None:
            reasons.append(f"unknown_fact:{fid}")
            continue
        if not is_evidence_url(fact.source_url):
            reasons.append(f"no_evidence_url:{fid}")
        when = fact.evidence_date
        if when is None:
            reasons.append(f"undated:{fid}")
        elif when > today:
            reasons.append(f"future_dated:{fid}")
        elif (today - when).days > max_age_days:
            reasons.append(f"stale:{fid}")
    return GuardResult(not reasons, tuple(reasons))
