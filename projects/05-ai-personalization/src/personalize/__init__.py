"""First-line personalisation that cannot ship an unsupported claim."""

from .decide import Decision, Outcome, decide
from .facts import Fact, FactKind, is_evidence_url
from .generator import (
    GENERATOR_SYSTEM,
    ContractError,
    DroppedFact,
    GenerationResult,
    build_generator_input,
    check_contract,
    generate_first_line,
    looks_like_instruction,
    screen_facts,
)
from .guard import GuardResult, citation_guard, fact_problems
from .llm import FakeLLMClient, LLMClient, LLMError, LLMResponse
from .pipeline import personalise
from .qa import Campaign, QaResult, qa_check
from .reviewer import (
    REVIEW_SCHEMA,
    REVIEWER_SYSTEM,
    ReviewResult,
    numbers_in,
    parse_review,
    review_line,
    unsupported_numbers,
)
from .schema import (
    FIRST_LINE_SCHEMA,
    FirstLineRecord,
    LineStatus,
    ParseError,
    parse_output,
)

__version__ = "0.0.4"

__all__ = [
    "FIRST_LINE_SCHEMA",
    "GENERATOR_SYSTEM",
    "REVIEWER_SYSTEM",
    "REVIEW_SCHEMA",
    "ReviewResult",
    "numbers_in",
    "parse_review",
    "personalise",
    "review_line",
    "unsupported_numbers",
    "ContractError",
    "DroppedFact",
    "FakeLLMClient",
    "GenerationResult",
    "LLMClient",
    "LLMError",
    "LLMResponse",
    "build_generator_input",
    "check_contract",
    "fact_problems",
    "generate_first_line",
    "looks_like_instruction",
    "screen_facts",
    "Campaign",
    "Decision",
    "Fact",
    "FactKind",
    "FirstLineRecord",
    "GuardResult",
    "LineStatus",
    "Outcome",
    "ParseError",
    "QaResult",
    "citation_guard",
    "decide",
    "is_evidence_url",
    "parse_output",
    "qa_check",
]
