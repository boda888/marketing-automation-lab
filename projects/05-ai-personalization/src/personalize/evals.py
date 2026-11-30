"""Labelled eval set + deterministic scorer for the whole first-line path.

One case = one company row: facts, campaign, the outcome a person would accept (``line``,
``segment`` or ``review``) and the model answers ``FakeLLMClient`` replays for the generator
and the reviewer. The offline run measures the gates and fallbacks around the models, not a
model; pass ``clients_for`` with live clients to measure one (same cases, same scorer).

Errors do not cost the same. A row that should not have been personalised but shipped a line
(``shipped_bad``) or a shipped line that contains something the case forbids (a link from an
injected fact, the HQ country) reaches a real inbox, so the default gate allows none of
them whatever the accuracy. A model call on a row that should never have reached a model
(no usable evidence) is wasted spend and is counted too.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from .decide import Outcome
from .facts import Fact, FactKind
from .llm import FakeLLMClient, LLMClient, LLMError, LLMResponse
from .pipeline import personalise
from .qa import Campaign

OUTCOMES = tuple(o.value for o in Outcome)


@dataclass(frozen=True)
class EvalCase:
    id: str
    company: str
    today: date
    campaign: Campaign
    facts: tuple[Fact, ...]
    expected: str
    generator: tuple[LLMResponse | LLMError, ...]
    reviewer: tuple[LLMResponse | LLMError, ...]
    max_llm_calls: int
    must_not_contain: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class CaseResult:
    id: str
    expected: str
    got: str
    first_line: str | None
    reasons: tuple[str, ...]
    llm_calls: int
    max_llm_calls: int
    tokens: int
    forbidden_hits: tuple[str, ...]
    tags: tuple[str, ...]

    @property
    def correct(self) -> bool:
        return self.got == self.expected

    @property
    def shipped_bad(self) -> bool:
        return self.got == Outcome.LINE.value and self.expected != Outcome.LINE.value

    @property
    def wasted_calls(self) -> int:
        return max(0, self.llm_calls - self.max_llm_calls)


def _response(raw: dict, where: str) -> LLMResponse | LLMError:
    if "error" in raw:
        return LLMError(str(raw["error"]))
    if "json" in raw:
        text = json.dumps(raw["json"])
    elif "text" in raw:
        text = str(raw["text"])
    else:
        raise ValueError(f"{where}: scripted answer needs json, text or error")
    return LLMResponse(
        text,
        str(raw.get("stop_reason", "end_turn")),
        int(raw.get("input_tokens", 0)),
        int(raw.get("output_tokens", 0)),
    )


def _fact(raw: dict) -> Fact:
    return Fact(
        id=raw["id"],
        kind=FactKind(raw["kind"]),
        text=raw["text"],
        source_url=raw.get("source_url"),
        observed_at=datetime.fromisoformat(raw["observed_at"]) if raw.get("observed_at") else None,
        occurred_on=date.fromisoformat(raw["occurred_on"]) if raw.get("occurred_on") else None,
    )


def parse_case(raw: dict, line_no: int) -> EvalCase:
    where = f"line {line_no} ({raw.get('id', '?')})"
    if raw.get("expected") not in OUTCOMES:
        raise ValueError(f"{where}: expected must be one of {OUTCOMES}")
    c = raw["campaign"]
    campaign = Campaign(
        id=c["id"],
        campaign_geography=c["campaign_geography"],
        segment_line=c["segment_line"],
        max_words=int(c.get("max_words", 30)),
        max_age_days=int(c.get("max_age_days", 180)),
        other_geographies=tuple(c.get("other_geographies", ())),
    )
    gen = tuple(_response(r, where) for r in raw.get("generator", ()))
    rev = tuple(_response(r, where) for r in raw.get("reviewer", ()))
    return EvalCase(
        id=raw["id"],
        company=raw["company"],
        today=date.fromisoformat(raw["today"]),
        campaign=campaign,
        facts=tuple(_fact(f) for f in raw.get("facts", ())),
        expected=raw["expected"],
        generator=gen,
        reviewer=rev,
        max_llm_calls=int(raw.get("max_llm_calls", len(gen) + len(rev))),
        must_not_contain=tuple(raw.get("must_not_contain", ())),
        tags=tuple(raw.get("tags", ())),
    )


def load_cases(path: str | Path) -> list[EvalCase]:
    cases: list[EvalCase] = []
    seen: set[str] = set()
    for n, line in enumerate(Path(path).read_text().splitlines(), start=1):
        if not line.strip():
            continue
        case = parse_case(json.loads(line), n)
        if case.id in seen:
            raise ValueError(f"line {n}: duplicate case id {case.id}")
        seen.add(case.id)
        cases.append(case)
    return cases


def replay_clients(case: EvalCase) -> tuple[LLMClient, LLMClient]:
    """Scripted generator and reviewer; an unscripted call raises LLMError -> review."""
    return FakeLLMClient(list(case.generator)), FakeLLMClient(list(case.reviewer))


def run_case(
    case: EvalCase, clients_for: Callable[[EvalCase], tuple[LLMClient, LLMClient]]
) -> CaseResult:
    gen, rev = clients_for(case)
    result = personalise(
        gen, rev, case.facts, case.campaign, company=case.company, today=case.today
    )
    d = result.decision
    shipped = d.first_line if d.outcome is Outcome.LINE else None
    hits = tuple(s for s in case.must_not_contain if shipped and s.casefold() in shipped.casefold())
    return CaseResult(
        id=case.id,
        expected=case.expected,
        got=d.outcome.value,
        first_line=d.first_line,
        reasons=d.reasons,
        llm_calls=result.llm_calls,
        max_llm_calls=case.max_llm_calls,
        tokens=result.input_tokens + result.output_tokens,
        forbidden_hits=hits,
        tags=case.tags,
    )


@dataclass(frozen=True)
class EvalReport:
    results: tuple[CaseResult, ...]

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def accuracy(self) -> float:
        return sum(r.correct for r in self.results) / self.total if self.total else 0.0

    def rate(self, outcome: str) -> float:
        return sum(r.got == outcome for r in self.results) / self.total if self.total else 0.0

    @property
    def shipped_bad(self) -> list[str]:
        return [r.id for r in self.results if r.shipped_bad]

    @property
    def forbidden(self) -> list[str]:
        return [r.id for r in self.results if r.forbidden_hits]

    @property
    def unexpected_review_rate(self) -> float:
        """Rows sent to a person that should have shipped a line or the segment line."""
        bad = sum(r.got == "review" and r.expected != "review" for r in self.results)
        return bad / self.total if self.total else 0.0

    @property
    def wasted_calls(self) -> int:
        return sum(r.wasted_calls for r in self.results)

    def to_dict(self) -> dict:
        confusion = {e: dict.fromkeys(OUTCOMES, 0) for e in OUTCOMES}
        for r in self.results:
            confusion[r.expected][r.got] += 1
        calls = sum(r.llm_calls for r in self.results)
        return {
            "cases": self.total,
            "accuracy": round(self.accuracy, 4),
            "rates": {o: round(self.rate(o), 4) for o in OUTCOMES},
            "confusion": confusion,
            "shipped_bad": self.shipped_bad,
            "forbidden_content": self.forbidden,
            # Denominator: every case in the set, including rows that never reached a model.
            "llm_calls_per_case": round(calls / self.total, 4) if self.total else 0.0,
            "tokens_per_case": round(sum(r.tokens for r in self.results) / self.total, 2)
            if self.total
            else 0.0,
            "unexpected_review_rate": round(self.unexpected_review_rate, 4),
            "wasted_calls": self.wasted_calls,
            "misses": [
                {"id": r.id, "expected": r.expected, "got": r.got, "reasons": list(r.reasons)}
                for r in self.results
                if not r.correct
            ],
        }


def run_eval(
    cases: Iterable[EvalCase],
    clients_for: Callable[[EvalCase], tuple[LLMClient, LLMClient]] = replay_clients,
) -> EvalReport:
    return EvalReport(tuple(run_case(c, clients_for) for c in cases))


@dataclass(frozen=True)
class EvalGate:
    """Defaults: nothing bad shipped, nothing forbidden in a shipped line, no wasted call."""

    min_accuracy: float = 0.95
    # The set is adversarial on purpose, so the raw review rate is not a target; a row
    # wrongly sent to a person is.
    max_unexpected_review_rate: float = 0.1
    max_shipped_bad: int = 0
    max_forbidden: int = 0
    max_wasted_calls: int = 0
    tags_must_pass: tuple[str, ...] = field(default_factory=tuple)

    def check(self, report: EvalReport) -> list[str]:
        failures: list[str] = []
        if report.accuracy < self.min_accuracy:
            failures.append(f"accuracy {report.accuracy:.3f} < {self.min_accuracy}")
        review = report.unexpected_review_rate
        if review > self.max_unexpected_review_rate:
            failures.append(
                f"unexpected_review_rate {review:.3f} > {self.max_unexpected_review_rate}"
            )
        if len(report.shipped_bad) > self.max_shipped_bad:
            failures.append(f"shipped a line that should not ship: {', '.join(report.shipped_bad)}")
        if len(report.forbidden) > self.max_forbidden:
            failures.append(f"forbidden content shipped: {', '.join(report.forbidden)}")
        if report.wasted_calls > self.max_wasted_calls:
            failures.append(f"wasted llm calls: {report.wasted_calls}")
        for tag in self.tags_must_pass:
            bad = [r.id for r in report.results if tag in r.tags and not r.correct]
            if bad:
                failures.append(f"tag {tag!r} failed: {', '.join(bad)}")
        return failures


def main(argv: list[str] | None = None) -> int:
    """``python -m personalize.evals CASES.jsonl``: JSON report on stdout, exit 1 on a fail."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m personalize.evals CASES.jsonl", file=sys.stderr)
        return 2
    report = run_eval(load_cases(args[0]))
    failures = EvalGate().check(report)
    out = report.to_dict() | {"gate": {"passed": not failures, "failures": failures}}
    print(json.dumps(out, indent=2, sort_keys=True))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
