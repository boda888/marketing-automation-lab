"""Read MoltSets responses into waterfall answers and ladder checks.

Shapes and rules from MoltSets' own CLI (``@moltsets/cli`` 0.3.0, generated from the vendor
OpenAPI spec; R1 note 2026-12-17). Not called live.

- Every tool answers with an envelope ``{"results": ..., "status": "ok" | "not_found",
  "metadata": ...}``. ``not_found`` is a normal miss, HTTP 200, not charged.
- A ``not_found`` that carries a plan boundary is **withheld**, not a miss. Either
  ``results.personal_email_redacted`` is an object (personal email held back past the Team /
  Max cap of 15,000 per 5 h; it resets on its own, ``retry_after`` in seconds), or
  ``metadata.personal_email_restricted`` / ``metadata.identity_hashes_restricted`` is true
  (not on this plan). The CLI writes these rows as ``restricted`` and says "report these as
  plan limits, not as missing data"; here they become ``ProviderResult(withheld=...)`` so the
  waterfall neither counts them as not found nor pays the next provider by default.
- Each email carries a send-safety grade A-F (``risk_score``, or ``<key>_risk_score`` for other
  email keys). It measures deliverability, not identity. A missing grade means the scoring
  lookup was degraded and is read as F. A finder's grade is the finder's own label, so it is
  kept as ``provider_status`` context, never as a verification (see ``ladder``). The exception
  is D (hard invalid, bounce, complaint or spam trap: "never send"): a D address is not an
  answer, so the waterfall moves on to the next provider.
- ``validate_emails`` is a separate check product (≤ 1,000 addresses per call, results as a
  list of ``{email, status, sub_status, risk_score}``, the verdict in ``status``). Verdicts
  ``valid``, ``invalid``, ``catch-all``, ``spamtrap``, ``abuse``, ``do_not_mail`` map to
  ladder checks; ``unknown`` (free, "no signal") is an ``unknown`` check. A D grade on a
  ``valid`` verdict is read as do-not-mail: the grade records a bounce or complaint the
  verdict does not.
- Anything else (an error body, an unknown status, a grade outside A-F) raises instead of
  guessing.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from enrichment.ladder import CheckResult, EmailCheck, normalise_email
from enrichment.models import ProviderResult, clean

CHECKER = "moltsets"
GRADES = frozenset("ABCDF")
NEVER_SEND = "D"
MISSING_GRADE = "F"

# Plan boundaries in the order the CLI reports them (``planNotes`` in dist/cli.js).
REDACTED = "personal_email_redacted"
METADATA_BOUNDARIES = ("personal_email_restricted", "identity_hashes_restricted")

VALIDATION_VERDICTS = {
    "valid": CheckResult.VALID,
    "invalid": CheckResult.INVALID,
    "catch-all": CheckResult.CATCH_ALL,
    "spamtrap": CheckResult.DO_NOT_MAIL,
    "abuse": CheckResult.DO_NOT_MAIL,
    "do_not_mail": CheckResult.DO_NOT_MAIL,
}


class MoltSetsReadError(ValueError):
    """The body is not an envelope this reader understands: nothing was read from it."""


def _envelope(body: object) -> tuple[str, Any, Mapping[str, Any]]:
    if not isinstance(body, Mapping):
        raise MoltSetsReadError(f"expected a JSON object, got {type(body).__name__}")
    if body.get("error") is not None:
        raise MoltSetsReadError(f"MoltSets error body: {body['error']!r}")
    status = clean(body.get("status"))
    if status not in ("ok", "not_found"):
        raise MoltSetsReadError(f"unknown MoltSets status {body.get('status')!r}")
    metadata = body.get("metadata")
    return status, body.get("results"), metadata if isinstance(metadata, Mapping) else {}


def plan_boundary(results: Any, metadata: Mapping[str, Any]) -> str | None:
    """The plan boundary a response reports, e.g. ``personal_email_redacted (resets in 3600 s)``."""
    reasons: list[str] = []
    if isinstance(results, Mapping) and isinstance(results.get(REDACTED), Mapping):
        retry = results[REDACTED].get("retry_after")
        retry_ok = isinstance(retry, int | float) and not isinstance(retry, bool)
        reasons.append(f"{REDACTED} (resets in {retry:g} s)" if retry_ok else REDACTED)
    reasons.extend(flag for flag in METADATA_BOUNDARIES if metadata.get(flag) is True)
    return "; ".join(reasons) or None


def risk_grade(results: Mapping[str, Any], email_key: str = "email") -> str:
    """The A-F grade for ``email_key``; missing or blank reads as F, anything else raises."""
    key = "risk_score" if email_key == "email" else f"{email_key}_risk_score"
    raw = clean(results.get(key))
    if raw is None:
        return MISSING_GRADE
    grade = raw.upper()
    if grade not in GRADES:
        raise MoltSetsReadError(f"unknown MoltSets risk grade {raw!r} in {key!r}")
    return grade


def read_email_lookup(
    body: object, *, email_key: str = "email", cost: float = 0.0
) -> ProviderResult:
    """One single-lookup envelope (``linkedin_to_best_email``, ``..._business_email``, ...).

    ``cost`` is what the caller's plan charges for a hit; a miss or a withheld answer is free.
    """
    status, results, metadata = _envelope(body)
    if status == "not_found":
        return ProviderResult(withheld=plan_boundary(results, metadata), provider_status=status)
    if not isinstance(results, Mapping):
        raise MoltSetsReadError("status 'ok' without a results object")
    email = clean(results.get(email_key))
    if email is None:
        return ProviderResult(provider_status=f"ok/no {email_key}")
    grade = risk_grade(results, email_key)
    if grade == NEVER_SEND:
        return ProviderResult(provider_status=f"risk:{grade}", cost=cost)
    return ProviderResult(value=email, provider_status=f"risk:{grade}", cost=cost)


class ValidationRead(BaseModel):
    """What one ``validate_emails`` answer says about the addresses that were asked about."""

    checks: list[EmailCheck] = Field(default_factory=list, description="One per answered address")
    failed: dict[str, str] = Field(
        default_factory=dict, description="Address -> error for that item: not checked, re-check"
    )
    missing: list[str] = Field(
        default_factory=list, description="Asked about, absent from the answer: not checked"
    )


def _validation_items(results: Any) -> list[Any]:
    if isinstance(results, list):
        return results
    if isinstance(results, Mapping) and isinstance(results.get("results"), list):
        return results["results"]
    raise MoltSetsReadError("validate_emails answer without a list of results")


def _validation_check(item: Mapping[str, Any], email: str, checked_at: datetime) -> EmailCheck:
    verdict = (clean(item.get("status")) or "unknown").lower()
    if verdict == "unknown":
        result, code = CheckResult.UNKNOWN, "unknown"
    else:
        if verdict not in VALIDATION_VERDICTS:
            raise MoltSetsReadError(f"unknown MoltSets verdict {item.get('status')!r}")
        grade = risk_grade(item)
        result = VALIDATION_VERDICTS[verdict]
        if result is CheckResult.VALID and grade == NEVER_SEND:
            result = CheckResult.DO_NOT_MAIL
        sub = clean(item.get("sub_status"))
        code = "/".join(part for part in (verdict, sub, f"risk:{grade}") if part)
    return EmailCheck(
        email=email, checker=CHECKER, checked_at=checked_at, result=result, provider_status=code
    )


def read_validation(body: object, asked: Sequence[str], *, checked_at: datetime) -> ValidationRead:
    """A ``validate_emails`` envelope (≤ 1,000 addresses) as ladder checks, matched by address.

    Items are matched to ``asked`` by their echoed ``email``, never by position. An item for an
    address nobody asked about raises: it would verify the wrong person. An item with an
    ``error`` is failed, not checked; an asked address with no item is missing.
    """
    status, results, _ = _envelope(body)
    wanted = {normalise_email(a): a for a in asked}
    read = ValidationRead()
    if status == "not_found" and not results:
        items: list[Any] = [{"email": a, "status": "unknown"} for a in asked]
    else:
        items = _validation_items(results)
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, Mapping):
            raise MoltSetsReadError(f"validate_emails item is not an object: {item!r}")
        answered = clean(item.get("email"))
        if answered is None:
            raise MoltSetsReadError(f"validate_emails item without an email: {item!r}")
        key = normalise_email(answered)
        if key not in wanted:
            raise MoltSetsReadError(f"verdict for {answered!r}, which was not asked about")
        seen.add(key)
        error = clean(item.get("error"))
        if error is not None:
            read.failed[wanted[key]] = error
            continue
        read.checks.append(_validation_check(item, wanted[key], checked_at))
    read.missing = [a for k, a in wanted.items() if k not in seen]
    return read
