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


def fact_problems(fact: Fact, today: date, max_age_days: int) -> tuple[str, ...]:
    """Why a fact cannot back a claim (empty = usable): no evidence URL, no date, a date
    in the future or older than the campaign allows."""
    problems: list[str] = []
    if not is_evidence_url(fact.source_url):
        problems.append("no_evidence_url")
    when = fact.evidence_date
    if when is None:
        problems.append("undated")
    elif when > today:
        problems.append("future_dated")
    elif (today - when).days > max_age_days:
        problems.append("stale")
    return tuple(problems)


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
        reasons.extend(f"{p}:{fid}" for p in fact_problems(fact, today, max_age_days))
    return GuardResult(not reasons, tuple(reasons))
