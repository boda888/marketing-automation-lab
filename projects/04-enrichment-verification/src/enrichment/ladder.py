"""Email status ladder: found -> checked (checker + date) -> verified, never by arithmetic.

PRACTICE: a "found" email was reported as "valid", and the rows left after removing the
invalid ones were called "verified". Here a status is earned per address, from explicit
checks of *that* address:

    found     an address and the provider that supplied it; no usable check yet
    checked   a named checker looked at it on a known date, but the verdict is not a clean
              "valid" from an independent checker (catch-all, unknown, or the finder's own label)
    verified  the deciding check says valid, it is fresh, and the checker is not the finder
    invalid   the deciding check says invalid or do-not-mail (spam trap, abuse, ...)

Rules:
- Checks of another address (an old employer's email, a typo variant) are ignored.
- Checks older than ``max_age`` do not count: a stale "valid" falls back to ``found``.
- The deciding check is the newest fresh check with a conclusive result; ``unknown`` decides
  only when nothing else is fresh. Same timestamp: the most cautious result wins.
- The finder's own status (``ProviderResult.provider_status``) is context, not truth: by default
  a check by the provider that found the address cannot verify it.
- A check dated after ``now`` is a data error and raises: dates are evidence.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator

from enrichment.coverage import Ratio
from enrichment.models import WaterfallOutcome, WaterfallStatus, clean

EMAILS_FOUND = "emails found"
DEFAULT_MAX_AGE = timedelta(days=90)


class CheckResult(StrEnum):
    VALID = "valid"
    INVALID = "invalid"
    CATCH_ALL = "catch_all"  # the domain accepts every address: deliverability unknowable
    UNKNOWN = "unknown"  # the checker could not decide (timeout, greylisting, ...)
    DO_NOT_MAIL = "do_not_mail"  # deliverable but must not be mailed (trap, abuse, ...)


# Higher = more cautious; breaks ties between checks with the same timestamp.
_CAUTION = {
    CheckResult.VALID: 0,
    CheckResult.CATCH_ALL: 1,
    CheckResult.UNKNOWN: 2,
    CheckResult.INVALID: 3,
    CheckResult.DO_NOT_MAIL: 4,
}

# ZeroBounce ``status`` values (zerobouncesdk 2.2.4, ZBValidateStatus).
ZEROBOUNCE_STATUS = {
    "valid": CheckResult.VALID,
    "invalid": CheckResult.INVALID,
    "catch-all": CheckResult.CATCH_ALL,
    "unknown": CheckResult.UNKNOWN,
    "": CheckResult.UNKNOWN,
    "spamtrap": CheckResult.DO_NOT_MAIL,
    "abuse": CheckResult.DO_NOT_MAIL,
    "do_not_mail": CheckResult.DO_NOT_MAIL,
}

# Sub-statuses that keep a ZeroBounce ``valid`` from verifying; ``valid`` with one is read as
# ``unknown`` (the lab cannot decide) and the sub-status is kept as context.
# - ``ai_agent_mailbox`` comes with ``valid`` or ``catch-all`` (vendor MCP 0.8.0 README, R3
#   2026-12-19; its meaning is not documented). An AI agent's inbox is not yet a person to
#   prospect; with ``catch-all`` it is already held as catch-all.
# - ``allowed`` means the address matched the account owner's own allow filter: the owner's
#   rule, not a mailbox check, so it cannot verify (R3 2026-12-19).
ZEROBOUNCE_HELD_SUB_STATUSES = frozenset({"ai_agent_mailbox", "allowed"})

# NeverBounce single-check ``result`` names and their numeric codes 0-4 (VerifyStatus /
# VerifyStatusCode in NeverBounce's n8n node 1.0.20). A disposable inbox may accept mail but
# is not a person to prospect, so it is do-not-mail, not invalid.
NEVERBOUNCE_RESULT = {
    "valid": CheckResult.VALID,
    "invalid": CheckResult.INVALID,
    "disposable": CheckResult.DO_NOT_MAIL,
    "catchall": CheckResult.CATCH_ALL,
    "unknown": CheckResult.UNKNOWN,
}
_NEVERBOUNCE_CODES = ("valid", "invalid", "disposable", "catchall", "unknown")

# MillionVerifier single-check ``resultcode`` -> ``result`` (developer.millionverifier.com spec
# as embedded, fetched 2026-12-08, in @corsair-dev/millionverifier 0.1.0 — R3 2026-12-19).
# Code 4 ``error`` is not a verdict about the address: it raises (see from_millionverifier).
# A disposable inbox may accept mail but is not a person to prospect: do-not-mail.
MILLIONVERIFIER_RESULT = {
    "ok": CheckResult.VALID,
    "catch_all": CheckResult.CATCH_ALL,
    "unknown": CheckResult.UNKNOWN,
    "disposable": CheckResult.DO_NOT_MAIL,
    "invalid": CheckResult.INVALID,
}
_MILLIONVERIFIER_CODES = {
    1: "ok",
    2: "catch_all",
    3: "unknown",
    4: "error",
    5: "disposable",
    6: "invalid",
}


class EmailStatus(StrEnum):
    FOUND = "found"
    CHECKED = "checked"
    VERIFIED = "verified"
    INVALID = "invalid"


def normalise_email(email: str) -> str:
    """Compare addresses case-insensitively and without surrounding blanks."""
    return email.strip().lower()


class EmailCheck(BaseModel):
    """One verification of one address by one named checker at one time."""

    email: str = Field(min_length=3)
    checker: str = Field(min_length=1, description="Provider that ran the check")
    checked_at: datetime = Field(description="When the check ran; timezone required")
    result: CheckResult
    provider_status: str | None = Field(
        default=None, description="The checker's own code (e.g. 'catch-all/role_based')"
    )

    @field_validator("checker")
    @classmethod
    def _checker_named(cls, v: str) -> str:
        cleaned = clean(v)
        if cleaned is None:
            raise ValueError(f"checker must name a provider, not {v!r}")
        return cleaned

    @field_validator("checked_at")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None or v.utcoffset() is None:
            raise ValueError("checked_at needs a timezone: a check date must be unambiguous")
        return v

    @classmethod
    def from_zerobounce(
        cls, email: str, status: str, sub_status: str = "", *, checked_at: datetime
    ) -> EmailCheck:
        """Map a ZeroBounce validate result; unmapped statuses raise instead of guessing.

        ``valid`` with a sub-status in ``ZEROBOUNCE_HELD_SUB_STATUSES`` reads as ``unknown``.
        """
        key = status.strip().lower()
        if key not in ZEROBOUNCE_STATUS:
            raise ValueError(f"unknown ZeroBounce status {status!r}")
        sub = sub_status.strip().lower()
        code = f"{key}/{sub}" if sub else key
        result = ZEROBOUNCE_STATUS[key]
        if result is CheckResult.VALID and sub in ZEROBOUNCE_HELD_SUB_STATUSES:
            result = CheckResult.UNKNOWN
        return cls(
            email=email,
            checker="zerobounce",
            checked_at=checked_at,
            result=result,
            provider_status=code,
        )

    @classmethod
    def from_neverbounce(
        cls, email: str, result: str | int, flags: Sequence[str] = (), *, checked_at: datetime
    ) -> EmailCheck:
        """Map a NeverBounce single-check ``result`` (name or code 0-4); unmapped raises.

        Pass ``result``, never the n8n node's ``email_verified``: that flag is true for every
        address the node checked, invalid and catch-all included.
        """
        if isinstance(result, bool):
            raise ValueError(f"unknown NeverBounce result {result!r}")
        if isinstance(result, int):
            if not 0 <= result < len(_NEVERBOUNCE_CODES):
                raise ValueError(f"unknown NeverBounce result code {result!r}")
            key = _NEVERBOUNCE_CODES[result]
        else:
            key = result.strip().lower()
        if key not in NEVERBOUNCE_RESULT:
            raise ValueError(f"unknown NeverBounce result {result!r}")
        code = f"{key}/{','.join(flags)}" if flags else key
        return cls(
            email=email,
            checker="neverbounce",
            checked_at=checked_at,
            result=NEVERBOUNCE_RESULT[key],
            provider_status=code,
        )

    @classmethod
    def from_millionverifier(
        cls, body: Mapping[str, Any], *, checked_at: datetime, email: str | None = None
    ) -> EmailCheck:
        """Map one MillionVerifier ``GET /api/v3`` answer, keyed on ``resultcode`` 1-6.

        MillionVerifier reports failures inside an HTTP 200 body, so this refuses, rather than
        maps, anything that is not a verdict on a real check:
        - ``resultcode`` 4, ``result`` ``"error"`` or a non-empty ``error`` raise: the address
          was not checked (retry / alert), it is never ``invalid`` or ``unknown``;
        - ``livemode`` other than ``true`` raises: a demo key returns believable results;
        - ``resultcode`` and ``result`` must both be present and agree; unmapped values raise;
        - ``email`` (when given) must match the body's ``email``.
        ``subresult`` is kept as context in ``provider_status``.
        """
        if not isinstance(body, Mapping):
            raise ValueError("a MillionVerifier answer must be a JSON object")
        error = body.get("error")
        if error not in (None, "") or str(body.get("result", "")).strip().lower() == "error":
            raise ValueError(f"MillionVerifier call failed, address not checked: {error!r}")
        if body.get("livemode") is not True:
            raise ValueError("MillionVerifier answer is not livemode: demo-key results are refused")

        code = body.get("resultcode")
        if isinstance(code, str) and code.strip().isdigit():
            code = int(code)
        if isinstance(code, bool) or code not in _MILLIONVERIFIER_CODES:
            raise ValueError(f"unknown MillionVerifier resultcode {body.get('resultcode')!r}")
        name = _MILLIONVERIFIER_CODES[code]
        if name == "error":
            raise ValueError("MillionVerifier resultcode 4 (error): address not checked")
        result = body.get("result")
        if not isinstance(result, str) or result.strip().lower() != name:
            raise ValueError(f"MillionVerifier resultcode {code} disagrees with result {result!r}")

        address = body.get("email")
        if not isinstance(address, str) or clean(address) is None:
            raise ValueError("MillionVerifier answer names no email")
        if email is not None and normalise_email(email) != normalise_email(address):
            raise ValueError(f"MillionVerifier answer is for {address!r}, not {email!r}")

        sub = body.get("subresult")
        sub = sub.strip().lower() if isinstance(sub, str) else ""
        return cls(
            email=address.strip(),
            checker="millionverifier",
            checked_at=checked_at,
            result=MILLIONVERIFIER_RESULT[name],
            provider_status=f"{name}/{sub}" if sub else name,
        )


class EmailAssessment(BaseModel):
    email: str
    found_by: str
    status: EmailStatus
    reason: str = Field(description="Short code: why this rung and not the next")
    deciding_check: EmailCheck | None = None
    checks_used: int = Field(0, description="Fresh checks of this address")
    checks_ignored: dict[str, int] = Field(
        default_factory=dict, description="Checks not used, by reason (other_address, stale)"
    )

    @property
    def sendable(self) -> bool:
        return self.status is EmailStatus.VERIFIED


def _deciding(checks: Sequence[EmailCheck]) -> EmailCheck:
    conclusive = [c for c in checks if c.result is not CheckResult.UNKNOWN] or list(checks)
    return max(conclusive, key=lambda c: (c.checked_at, _CAUTION[c.result]))


def assess_email(
    email: str,
    found_by: str,
    checks: Sequence[EmailCheck],
    *,
    now: datetime,
    max_age: timedelta = DEFAULT_MAX_AGE,
    require_independent: bool = True,
) -> EmailAssessment:
    """Place one found address on the ladder from the checks given for it."""
    address = clean(email)
    finder = clean(found_by)
    if address is None or finder is None:
        raise ValueError("a found email needs both the address and the provider that found it")
    if now.tzinfo is None:
        raise ValueError("now needs a timezone")

    target = normalise_email(address)
    ignored: Counter[str] = Counter()
    fresh: list[EmailCheck] = []
    for check in checks:
        if check.checked_at > now:
            raise ValueError(f"check by {check.checker!r} is dated after now: {check.checked_at}")
        if normalise_email(check.email) != target:
            ignored["other_address"] += 1
        elif now - check.checked_at > max_age:
            ignored["stale"] += 1
        else:
            fresh.append(check)

    def result(status: EmailStatus, reason: str, check: EmailCheck | None = None):
        return EmailAssessment(
            email=address,
            found_by=finder,
            status=status,
            reason=reason,
            deciding_check=check,
            checks_used=len(fresh),
            checks_ignored=dict(ignored),
        )

    if not fresh:
        return result(EmailStatus.FOUND, "only_stale_checks" if ignored["stale"] else "no_check")

    check = _deciding(fresh)
    if check.result in (CheckResult.INVALID, CheckResult.DO_NOT_MAIL):
        return result(EmailStatus.INVALID, check.result.value, check)
    if check.result is not CheckResult.VALID:
        return result(EmailStatus.CHECKED, check.result.value, check)
    if require_independent and check.checker.lower() == finder.lower():
        return result(EmailStatus.CHECKED, "checked_by_finder_only", check)
    return result(EmailStatus.VERIFIED, "valid", check)


def assess_outcome(
    outcome: WaterfallOutcome,
    checks: Sequence[EmailCheck],
    *,
    now: datetime,
    max_age: timedelta = DEFAULT_MAX_AGE,
    require_independent: bool = True,
) -> EmailAssessment | None:
    """Ladder for a waterfall's email; ``None`` when the waterfall found nothing."""
    if outcome.status is not WaterfallStatus.FOUND or outcome.value is None:
        return None
    return assess_email(
        outcome.value,
        outcome.answered_by or "",
        checks,
        now=now,
        max_age=max_age,
        require_independent=require_independent,
    )


class LadderSummary(BaseModel):
    by_status: dict[EmailStatus, Ratio]
    by_reason: dict[str, int]

    @property
    def sendable(self) -> Ratio:
        return self.by_status[EmailStatus.VERIFIED]


def ladder_summary(assessments: Sequence[EmailAssessment]) -> LadderSummary:
    """Counts per rung over the emails found: unchecked addresses are never counted as valid."""
    seen: set[str] = set()
    for a in assessments:
        key = normalise_email(a.email)
        if key in seen:
            raise ValueError(f"{a.email!r} assessed twice: the denominator would double-count")
        seen.add(key)
    counts = Counter(a.status for a in assessments)
    total = len(assessments)
    return LadderSummary(
        by_status={
            s: Ratio(numerator=counts[s], denominator=total, denominator_name=EMAILS_FOUND)
            for s in EmailStatus
        },
        by_reason=dict(Counter(a.reason for a in assessments)),
    )
