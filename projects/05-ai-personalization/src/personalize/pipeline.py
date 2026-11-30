"""generator -> deterministic checks -> reviewer: one row in, one decision out."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date

from .facts import Fact
from .generator import GenerationResult, generate_first_line
from .llm import LLMClient
from .qa import Campaign
from .reviewer import review_line


def personalise(
    generator: LLMClient,
    reviewer: LLMClient,
    facts: Iterable[Fact],
    campaign: Campaign,
    *,
    company: str,
    today: date,
) -> GenerationResult:
    """Generator answer through ``decide()``, then the reviewer on a ``line`` decision.

    Usage (calls, tokens) is summed over both stages so cost per row is one number.
    """
    facts = list(facts)
    gen = generate_first_line(generator, facts, campaign, company=company, today=today)
    rev = review_line(reviewer, gen.decision, facts, campaign)
    return GenerationResult(
        decision=rev.decision,
        dropped_facts=gen.dropped_facts,
        llm_calls=gen.llm_calls + rev.llm_calls,
        input_tokens=gen.input_tokens + rev.input_tokens,
        output_tokens=gen.output_tokens + rev.output_tokens,
    )
