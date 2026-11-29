"""First-line personalisation that cannot ship an unsupported claim."""

from .decide import Decision, Outcome, decide
from .facts import Fact, FactKind, is_evidence_url
from .guard import GuardResult, citation_guard
from .qa import Campaign, QaResult, qa_check
from .schema import (
    FIRST_LINE_SCHEMA,
    FirstLineRecord,
    LineStatus,
    ParseError,
    parse_output,
)

__version__ = "0.0.1"

__all__ = [
    "FIRST_LINE_SCHEMA",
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
