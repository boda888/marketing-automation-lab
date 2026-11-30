"""LLM client interface, an offline fake, and Anthropic request / response helpers.

The lab never sends a request: ``anthropic_request`` builds the Messages API body with
structured output (``output_config.format``) and ``parse_anthropic_response`` reads one back,
so a live transport can be added later without touching the pipeline.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


class LLMError(Exception):
    """Transport / provider failure (timeout, 5xx, auth). Retries belong to the caller."""


@dataclass(frozen=True)
class LLMResponse:
    text: str
    stop_reason: str  # "end_turn" | "refusal" | "max_tokens" | ...
    input_tokens: int = 0
    output_tokens: int = 0


class LLMClient(Protocol):
    def complete(self, system: str, user: str, schema: dict, max_tokens: int) -> LLMResponse: ...


@dataclass
class FakeLLMClient:
    """Replays scripted responses (or raises scripted errors) and records every call."""

    script: list[LLMResponse | Exception]
    calls: list[dict] = field(default_factory=list)

    def complete(self, system: str, user: str, schema: dict, max_tokens: int) -> LLMResponse:
        self.calls.append(
            {"system": system, "user": user, "schema": schema, "max_tokens": max_tokens}
        )
        if not self.script:
            raise LLMError("fake client script exhausted")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def anthropic_request(model: str, system: str, user: str, schema: dict, max_tokens: int) -> dict:
    return {
        "model": model,
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": user}],
        "output_config": {"format": {"type": "json_schema", "schema": schema}},
    }


def parse_anthropic_response(body: dict) -> LLMResponse:
    """Text blocks joined; ``stop_reason`` and usage kept so refusals are never parsed."""
    text = "".join(
        block.get("text", "") for block in body.get("content", []) if block.get("type") == "text"
    )
    usage = body.get("usage") or {}
    return LLMResponse(
        text=text,
        stop_reason=str(body.get("stop_reason") or "unknown"),
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
    )
