"""The first-line record the model must return, and a strict parser for it.

The schema is written for grammar-constrained output (Anthropic ``output_config.format`` /
strict tools): every key required, ``additionalProperties: false``, no ``minLength`` /
``maxLength`` (unsupported there, so length is checked in code by ``qa``). Constrained
decoding still does not make the output trustworthy:

- ``stop_reason: "refusal"`` and ``"max_tokens"`` may carry text that does not match the
  schema, so they are rejected before parsing;
- string ``enum`` values may come back with different capitalisation, so ``status`` is
  compared case-insensitively and normalised;
- the API's citations feature cannot be combined with structured output, so claims cite
  evidence by fact id inside the record and ``guard`` checks those ids.

Source: platform.claude.com/docs/en/build-with-claude/structured-outputs (opened
2026-11-29). The parser never trusts the schema was enforced: a plain JSON-mode or fake
client goes through the same checks.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum


class LineStatus(StrEnum):
    LINE = "line"
    NO_HOOK_FOUND = "no_hook_found"


FIELDS = ("status", "line", "cited_fact_ids", "campaign_geography")

FIRST_LINE_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": [s.value for s in LineStatus]},
        "line": {
            "type": "string",
            "description": "One opening sentence; empty string when status is no_hook_found.",
        },
        "cited_fact_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Ids of the evidence facts every claim in the line rests on.",
        },
        "campaign_geography": {
            "type": "string",
            "description": "Copy the campaign geography given in the input; never infer it.",
        },
    },
    "required": list(FIELDS),
    "additionalProperties": False,
}

# Stop reasons whose text is a complete answer. Anything else (refusal, max_tokens,
# pause_turn, tool_use, unknown) is not parsed as a line.
COMPLETE_STOP_REASONS = frozenset({"end_turn", "stop_sequence"})


@dataclass(frozen=True)
class FirstLineRecord:
    status: LineStatus
    line: str
    cited_fact_ids: tuple[str, ...]
    campaign_geography: str


@dataclass(frozen=True)
class ParseError:
    reason: str
    detail: str = ""


def parse_output(text: str, stop_reason: str | None) -> FirstLineRecord | ParseError:
    """Model output -> record, or the reason it cannot be used. Never raises on bad input."""
    if stop_reason not in COMPLETE_STOP_REASONS:
        return ParseError("incomplete_output", f"stop_reason={stop_reason!r}")
    try:
        data = json.loads(text)
    except (TypeError, json.JSONDecodeError) as exc:
        return ParseError("not_json", str(exc))
    if not isinstance(data, dict):
        return ParseError("not_an_object", type(data).__name__)
    keys = set(data)
    if missing := sorted(set(FIELDS) - keys):
        return ParseError("missing_fields", ",".join(missing))
    if extra := sorted(keys - set(FIELDS)):
        return ParseError("unexpected_fields", ",".join(extra))

    status_raw, line = data["status"], data["line"]
    ids, geography = data["cited_fact_ids"], data["campaign_geography"]
    if not isinstance(status_raw, str):
        return ParseError("bad_type", "status")
    try:
        status = LineStatus(status_raw.strip().lower())
    except ValueError:
        return ParseError("bad_status", status_raw)
    if not isinstance(line, str):
        return ParseError("bad_type", "line")
    if not isinstance(geography, str):
        return ParseError("bad_type", "campaign_geography")
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        return ParseError("bad_type", "cited_fact_ids")

    line = " ".join(line.split())
    if status is LineStatus.LINE and not line:
        return ParseError("empty_line")
    if status is LineStatus.NO_HOOK_FOUND and (line or ids):
        # A "no hook" answer that still carries copy is contradictory: do not pick a side.
        return ParseError("no_hook_with_content")
    return FirstLineRecord(
        status=status,
        line=line,
        cited_fact_ids=tuple(dict.fromkeys(i.strip() for i in ids)),
        campaign_geography=geography.strip(),
    )
