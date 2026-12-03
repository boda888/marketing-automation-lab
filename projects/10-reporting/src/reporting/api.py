"""FastAPI service: raw events in, one reconciled report out.

    from reporting.api import create_app
    app = create_app(api_token="...")        # or app_from_env() reading REPORTING_API_TOKEN

``POST /v1/report``  (bearer token) -> ``{ok, alerts, text, funnel, reconciliations, cost,
                     ab_tests, ingest}`` (see ``reporting.report.build_report``)
``GET  /healthz``

Status codes are chosen for n8n's HTTP Request node (``neverError`` + ``fullResponse``):

- 200 whenever a report was computed — also when it carries alerts. ``ok: false`` means a
  person must look before the numbers are used (rejected / conflicting events, a vendor
  mismatch, a cost that could not be computed); the workflow routes on ``ok``, not on HTTP;
- 422 for a request that cannot produce a report (bad timezone, naive ``as_of``, unknown
  group field, a malformed aggregate or A/B spec): retrying cannot fix it;
- 401 for a missing or wrong bearer token.

Bad *events* are not a 422: one malformed webhook must not hide the week's report, so it
is counted in ``ingest.rejected`` and raises an alert instead.
"""

from __future__ import annotations

import hmac
import os
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import __version__
from .report import ReportError, build_report

MAX_EVENTS = 500_000


class SpendIn(BaseModel):
    start: str
    end: str
    campaign: str | None = None
    lines: list[dict[str, Any]] = Field(default_factory=list, max_length=10_000)


class ReportRequest(BaseModel):
    as_of: str
    events: list[dict[str, Any]] = Field(max_length=MAX_EVENTS)
    attributes: dict[str, dict[str, str]] | None = None
    tz: str = "UTC"
    grain: str = "week"
    by: list[str] = Field(default_factory=lambda: ["segment"], max_length=4)
    maturity_days: int = Field(default=14, ge=0, le=365)
    aggregates: list[dict[str, Any]] = Field(default_factory=list, max_length=200)
    tolerance: float = Field(default=0.0, ge=0, lt=1)
    spend: SpendIn | None = None
    ab_tests: list[dict[str, Any]] = Field(default_factory=list, max_length=50)


def create_app(api_token: str | None = None) -> FastAPI:
    app = FastAPI(title="10 reporting", version=__version__)

    def require_token(authorization: str | None = Header(default=None)) -> None:
        if api_token is None:
            return
        supplied = (authorization or "").removeprefix("Bearer ").encode()
        if not authorization or not hmac.compare_digest(supplied, api_token.encode()):
            raise HTTPException(401, "missing or wrong bearer token")

    @app.post("/v1/report", dependencies=[Depends(require_token)])
    def report(req: ReportRequest) -> JSONResponse:
        try:
            body = build_report(
                req.events,
                as_of=req.as_of,
                attributes=req.attributes,
                tz=req.tz,
                grain=req.grain,
                by=req.by,
                maturity_days=req.maturity_days,
                aggregates=req.aggregates,
                tolerance=req.tolerance,
                spend=None if req.spend is None else req.spend.model_dump(),
                ab_tests=req.ab_tests,
            )
        except ReportError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=422)
        return JSONResponse(body)

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True, "version": __version__}

    return app


def app_from_env() -> FastAPI:
    """App for `uvicorn --factory reporting.api:app_from_env`; refuses to start without a
    token, because the report body holds every lead's e-mail address."""
    token = os.environ.get("REPORTING_API_TOKEN", "").strip()
    if not token:
        raise RuntimeError("REPORTING_API_TOKEN is not set; refusing to serve without auth")
    return create_app(api_token=token)
