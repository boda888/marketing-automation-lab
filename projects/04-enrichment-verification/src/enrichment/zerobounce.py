"""Read a ZeroBounce validate / validatebatch response into ladder checks, refusing non-verdicts.

``EmailCheck.from_zerobounce`` maps one ``status`` string. A real response has more shapes
than that, and some of them are not a verdict at all (R3 note 2026-12-10, from
``@zerobounce/zero-bounce-sdk`` 5.1.1 types and ``@zerobounce/n8n-nodes-zerobounce`` 1.1.7
source; no live call):

- with ``greylist_processing`` on, a greylisted address answers with a body whose only key is
  ``Message`` while the re-check runs: that is **pending**, not ``unknown`` and not a result;
- ``validatebatch`` returns ``email_batch`` (results) and ``errors`` (``email_address`` +
  ``error``) side by side; the official n8n node emits the error entries as ordinary items
  without ``status``, so a filter on ``status != invalid`` lets them through. Here they are
  **failed** (not checked), never checks;
- an error for ``all`` addresses (bad key, no credits) or a top-level ``error`` is a failed
  call and raises;
- a result without ``address`` or ``status``, or for another address than the one asked
  about, raises — the SDK rejects the first, and the second would verify the wrong person.

The response's ``processed_at`` is not used as the check time: its timezone is not stated in
the material read, and a check date must be unambiguous. The caller passes ``checked_at``.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from enrichment.ladder import EmailCheck, normalise_email

_ALL = "all"


class ZeroBounceCallError(RuntimeError):
    """The whole call failed (bad key, no credits, error body): nothing was checked."""


class ZeroBounceRead(BaseModel):
    """What one ZeroBounce response says, split by how much of it is a verdict."""

    checks: list[EmailCheck] = Field(default_factory=list, description="Verdicts, one per address")
    pending: list[str] = Field(
        default_factory=list, description="Greylist re-check still running: ask again later"
    )
    failed: dict[str, str] = Field(
        default_factory=dict, description="Address -> ZeroBounce error: not checked, re-check"
    )


def _error_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _message_only(body: Mapping[str, Any]) -> bool:
    has_message = _error_text(body.get("Message", body.get("message"))) is not None
    return has_message and "status" not in body and "address" not in body


def _check(item: Any, checked_at: datetime) -> EmailCheck:
    if not isinstance(item, Mapping):
        raise ValueError(f"ZeroBounce result must be an object, got {type(item).__name__}")
    if "address" not in item or "status" not in item:
        raise ValueError("ZeroBounce result without address or status is not a verdict")
    address = item["address"]
    if not isinstance(address, str) or not address.strip():
        raise ValueError(f"ZeroBounce result has no usable address: {address!r}")
    status = item["status"]
    sub_status = item.get("sub_status") or ""
    if not isinstance(status, str) or not isinstance(sub_status, str):
        raise ValueError("ZeroBounce status and sub_status must be strings")
    return EmailCheck.from_zerobounce(address.strip(), status, sub_status, checked_at=checked_at)


def read_zerobounce(body: Any, *, checked_at: datetime, email: str | None = None) -> ZeroBounceRead:
    """Split a ``/validate`` or ``/validatebatch`` body into checks, pending and failed.

    ``email`` is the address that was asked about on a single ``/validate``: the result must
    be for it, and a greylist ``Message``-only body is pending for it. Batch bodies are
    recognised by ``email_batch`` / ``errors`` and need no ``email``.
    """
    if not isinstance(body, Mapping):
        raise ValueError(f"ZeroBounce response must be an object, got {type(body).__name__}")
    top_error = _error_text(body.get("error"))
    if top_error is not None:
        raise ZeroBounceCallError(f"ZeroBounce call failed: {top_error}")

    if "email_batch" in body or "errors" in body:
        return _read_batch(body, checked_at)

    if _message_only(body):
        if email is None:
            raise ValueError("a greylist Message-only body names no address: pass email=")
        return ZeroBounceRead(pending=[email.strip()])

    check = _check(body, checked_at)
    if email is not None and normalise_email(check.email) != normalise_email(email):
        raise ValueError(f"ZeroBounce answered for {check.email!r}, not for {email!r}")
    return ZeroBounceRead(checks=[check])


def _read_batch(body: Mapping[str, Any], checked_at: datetime) -> ZeroBounceRead:
    results = body.get("email_batch") or []
    errors = body.get("errors") or []
    if not isinstance(results, list) or not isinstance(errors, list):
        raise ValueError("ZeroBounce batch email_batch and errors must be lists")

    failed: dict[str, str] = {}
    for entry in errors:
        if not isinstance(entry, Mapping):
            raise ValueError("ZeroBounce batch error entry must be an object")
        address = _error_text(entry.get("email_address"))
        reason = _error_text(entry.get("error")) or "error without text"
        if address is None:
            raise ValueError("ZeroBounce batch error entry names no address")
        if address.lower() == _ALL:
            raise ZeroBounceCallError(f"ZeroBounce batch failed for all addresses: {reason}")
        failed[address] = reason

    checks: list[EmailCheck] = []
    for item in results:
        if isinstance(item, Mapping) and _message_only(item):
            raise ValueError("a Message-only item in a batch names no address")
        checks.append(_check(item, checked_at))

    checked = {normalise_email(c.email) for c in checks}
    both = sorted(a for a in failed if normalise_email(a) in checked)
    if both:
        raise ValueError(f"ZeroBounce batch both checked and failed: {both}")
    return ZeroBounceRead(checks=checks, failed=failed)
