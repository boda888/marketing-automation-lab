"""Standard Webhooks signature check (Smartlead's opt-in webhook signing).

Smartlead signs a webhook only after ``POST /webhook/{id}/signing-secret`` was called for it
(research R4 2026-12-20, from the third-party ``@corsair-dev/smartlead`` spec; Smartlead's own
docs were unreachable). It then follows the Standard Webhooks spec:

- headers ``webhook-id``, ``webhook-timestamp`` (unix seconds), ``webhook-signature``;
- signed content ``{webhook-id}.{webhook-timestamp}.{raw body}`` — the body bytes exactly as
  received, never re-serialised JSON;
- HMAC-SHA256 keyed with the base64-decoded part of ``whsec_<base64>`` (24–64 bytes);
- ``webhook-signature`` is a space-separated list of ``v1,<base64>``; any one match passes,
  which lets a sender rotate secrets without downtime. Other versions (``v1a`` is the
  asymmetric scheme) are skipped, never treated as a match;
- the timestamp must be within ±300 s of now (replay window).

Behaviour checked against the spec's reference Python library (``standardwebhooks``) and its
published signing test vector; stricter in two places: the timestamp must be digits only
(Corsair's verifier) and the decoded key must be 24–64 bytes (Smartlead's create rule).
Several receiver-side secrets may be configured, so the receiver can also rotate.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

SECRET_PREFIX = "whsec_"
TOLERANCE_SECONDS = 300
MIN_KEY_BYTES, MAX_KEY_BYTES = 24, 64
HEADER_NAMES = ("webhook-id", "webhook-timestamp", "webhook-signature")


class SigningConfigError(ValueError):
    """A configured signing secret is not a usable ``whsec_`` key (fix the config, not the
    delivery)."""


def decode_secret(secret: str) -> bytes:
    """``whsec_<standard base64>`` -> key bytes; raises ``SigningConfigError`` when unusable."""
    if not secret.startswith(SECRET_PREFIX):
        raise SigningConfigError("signing secret must start with 'whsec_'")
    try:
        key = base64.b64decode(secret[len(SECRET_PREFIX) :], validate=True)
    except (binascii.Error, ValueError):
        raise SigningConfigError("signing secret is not standard base64 after 'whsec_'") from None
    if not MIN_KEY_BYTES <= len(key) <= MAX_KEY_BYTES:
        raise SigningConfigError(
            f"signing secret decodes to {len(key)} bytes; expected {MIN_KEY_BYTES}-{MAX_KEY_BYTES}"
        )
    return key


def sign(secret: str, msg_id: str, timestamp: int, body: bytes) -> str:
    """The ``v1,<base64>`` signature a sender puts in ``webhook-signature``."""
    to_sign = f"{msg_id}.{timestamp}.".encode() + body
    digest = hmac.new(decode_secret(secret), to_sign, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def has_signature_headers(headers: Mapping[str, str]) -> bool:
    """True when any Standard Webhooks header is present (then the delivery must verify)."""
    lowered = {k.lower() for k in headers}
    return any(name in lowered for name in HEADER_NAMES)


@dataclass(frozen=True)
class Verified:
    msg_id: str  # stays the same across the sender's retries: the idempotency key
    timestamp: int


def verify(
    secrets: Sequence[str], headers: Mapping[str, str], body: bytes, *, now: datetime
) -> Verified | str:
    """Return ``Verified`` or a rejection reason. Never raises for a bad delivery; a bad
    configured secret raises ``SigningConfigError`` (fail loudly, not per request)."""
    keys = [decode_secret(s) for s in secrets]
    if not keys:
        raise SigningConfigError("no signing secret configured")
    h = {k.lower(): v for k, v in headers.items()}
    msg_id, ts_raw, sig_header = (h.get(name, "") for name in HEADER_NAMES)
    if not (msg_id and ts_raw and sig_header):
        return "signature headers missing (webhook-id, webhook-timestamp, webhook-signature)"
    if not ts_raw.isascii() or not ts_raw.isdigit():
        return "webhook-timestamp is not unix seconds"
    ts = int(ts_raw)
    skew = now.timestamp() - ts
    if skew > TOLERANCE_SECONDS:
        return f"webhook-timestamp {int(skew)} s old (> {TOLERANCE_SECONDS} s): possible replay"
    if -skew > TOLERANCE_SECONDS:
        return f"webhook-timestamp {int(-skew)} s in the future (> {TOLERANCE_SECONDS} s)"
    to_sign = f"{msg_id}.{ts_raw}.".encode() + body
    expected = [hmac.new(k, to_sign, hashlib.sha256).digest() for k in keys]
    for item in sig_header.split(" "):
        version, _, value = item.partition(",")
        if version != "v1" or not value:
            continue
        try:
            supplied = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError):
            continue
        # compare against every key (no short-circuit): timing does not reveal which key
        matches = [hmac.compare_digest(supplied, e) for e in expected]
        if any(matches):
            return Verified(msg_id=msg_id, timestamp=ts)
    return "no matching v1 signature"
