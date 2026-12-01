"""FastAPI service: one row (company + campaign + facts) -> one first-line decision.

The caller wires the model clients, so the service never picks a vendor account or a live
model on its own:

    from personalize.api import FirstLineService, create_app
    app = create_app(FirstLineService(generator=my_client, reviewer=my_client),
                     api_token="...")

``POST /v1/first-line``  (bearer token) one row -> ``{outcome, first_line, cited_fact_ids,
                         reasons, dropped_facts, usage}``
``GET  /healthz``

HTTP status is chosen for n8n's HTTP Request node (``neverError`` on, status read in a
Switch), the outcome for the sequencer:

- 200 for every decision: ``line`` (the model's line passed every gate), ``segment`` (the
  campaign's segment line; no evidence never becomes an invented hook) and ``review``
  (nothing is sent until a person looks). ``dropped_facts`` lists every fact the gate kept
  from the model, with its reasons, so a research step that keeps feeding homepages or
  stale dates shows up per row;
- 422 for a row that does not fit the request model (a retry cannot fix it: a person or the
  upstream step must);
- 500 ``contract`` when the prompt <-> schema <-> input contract is broken: a configuration
  fault that would hit every row, so the batch must stop, not fall back row by row;
- 503 ``no_model`` when a row has usable facts but no generator / reviewer client is
  configured: never answered with a segment line that would hide a missing model;
- 401 for a missing or wrong bearer token.

The route is a plain ``def``: FastAPI runs it in its thread pool, so a slow model call
blocks one worker thread, not the event loop. Keep the model client's timeout under n8n's
HTTP Request ``timeout`` option (default 10 000 ms in the node source; the shipped
workflow sets 60 000 ms because a row is up to two model calls).
"""

from __future__ import annotations

import hmac
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import __version__
from .facts import Fact, FactKind
from .generator import ContractError, GenerationResult, screen_facts
from .llm import LLMClient
from .pipeline import personalise
from .qa import Campaign

MAX_FACTS = 50
MAX_FACT_CHARS = 2_000

ShortText = Annotated[str, Field(min_length=1, max_length=200)]


class CampaignIn(BaseModel):
    id: ShortText
    campaign_geography: ShortText
    segment_line: str = Field(min_length=1, max_length=500)
    max_words: int = Field(default=30, ge=5, le=80)
    max_age_days: int = Field(default=180, ge=1, le=3650)
    # None = the library's default list; [] = deliberately no banned phrases.
    banned_phrases: list[ShortText] | None = Field(default=None, max_length=200)
    other_geographies: list[ShortText] = Field(default_factory=list, max_length=200)

    def to_campaign(self) -> Campaign:
        extra = {}
        if self.banned_phrases is not None:
            extra["banned_phrases"] = tuple(self.banned_phrases)
        return Campaign(
            id=self.id,
            campaign_geography=self.campaign_geography,
            segment_line=self.segment_line,
            max_words=self.max_words,
            max_age_days=self.max_age_days,
            other_geographies=tuple(self.other_geographies),
            **extra,
        )


class FactIn(BaseModel):
    id: ShortText
    kind: FactKind
    text: str = Field(max_length=MAX_FACT_CHARS)
    source_url: str | None = Field(default=None, max_length=2_000)
    observed_at: datetime | None = None
    occurred_on: date | None = None

    def to_fact(self) -> Fact:
        observed = self.observed_at
        if observed is not None and observed.tzinfo is None:
            observed = observed.replace(tzinfo=UTC)  # naive timestamps are read as UTC
        return Fact(self.id, self.kind, self.text, self.source_url, observed, self.occurred_on)


class FirstLineRequest(BaseModel):
    row_id: str | None = Field(default=None, max_length=200)  # echoed back for n8n's merge
    company: ShortText
    campaign: CampaignIn
    facts: list[FactIn] = Field(default_factory=list, max_length=MAX_FACTS)
    today: date | None = None  # pin for replays; default: the service clock (UTC date)


class NoModelError(RuntimeError):
    """A row needs a model call and no client is configured."""


class FirstLineService:
    def __init__(
        self,
        generator: LLMClient | None = None,
        reviewer: LLMClient | None = None,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.generator = generator
        self.reviewer = reviewer
        self.clock = clock

    def first_line(self, req: FirstLineRequest) -> dict:
        today = req.today or self.clock().astimezone(UTC).date()
        campaign = req.campaign.to_campaign()
        facts = [f.to_fact() for f in req.facts]
        if self.generator is None or self.reviewer is None:
            usable, _ = screen_facts(facts, today=today, max_age_days=campaign.max_age_days)
            if usable:
                raise NoModelError("row has usable facts but no generator / reviewer client")
            # No usable facts: personalise() decides without a call; a stub never runs.
        result = personalise(
            self.generator or _NeverCalled(),
            self.reviewer or _NeverCalled(),
            facts,
            campaign,
            company=req.company,
            today=today,
        )
        return result_dict(result, row_id=req.row_id, campaign_id=campaign.id, today=today)


class _NeverCalled:
    def complete(self, system, user, schema, max_tokens):  # pragma: no cover - guarded above
        raise NoModelError("model client called without being configured")


def result_dict(
    result: GenerationResult, *, row_id: str | None, campaign_id: str, today: date
) -> dict:
    d = result.decision
    return {
        "row_id": row_id,
        "campaign_id": campaign_id,
        "today": today.isoformat(),
        "outcome": d.outcome.value,
        "first_line": d.first_line,
        "cited_fact_ids": list(d.cited_fact_ids),
        "reasons": list(d.reasons),
        "dropped_facts": [
            {"fact_id": f.fact_id, "reasons": list(f.reasons)} for f in result.dropped_facts
        ],
        "usage": {
            "llm_calls": result.llm_calls,
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
        },
    }


def create_app(service: FirstLineService, api_token: str | None = None) -> FastAPI:
    app = FastAPI(title="05 first-line personalisation", version=__version__)

    def require_token(authorization: str | None = Header(default=None)) -> None:
        if api_token is None:
            return
        supplied = (authorization or "").removeprefix("Bearer ").encode()
        if not authorization or not hmac.compare_digest(supplied, api_token.encode()):
            raise HTTPException(401, "missing or wrong bearer token")

    @app.post("/v1/first-line", dependencies=[Depends(require_token)])
    def first_line(req: FirstLineRequest) -> JSONResponse:
        try:
            return JSONResponse(service.first_line(req))
        except ContractError as exc:
            body = {
                "row_id": req.row_id,
                "outcome": "error",
                "reason": "contract",
                "problems": list(exc.problems),
            }
            return JSONResponse(body, status_code=500)
        except NoModelError as exc:
            body = {"row_id": req.row_id, "outcome": "error", "reason": "no_model"}
            body["detail"] = str(exc)
            return JSONResponse(body, status_code=503)

    @app.get("/healthz")
    def healthz() -> dict:
        return {
            "ok": True,
            "version": __version__,
            "model_configured": service.generator is not None and service.reviewer is not None,
        }

    return app
