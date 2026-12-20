"""Webhook intake: authenticate, normalise and dedupe one vendor event before classification.

Order (each step can end the event; nothing is dropped without an outcome and a reason):

1. shape      the body must be a JSON object                          -> ``invalid``
2. auth       lemlist: ``secret`` echoed in the body, compared in constant time, then stripped
              (the hook is created with ``POST /hooks {targetUrl, secret}``). Smartlead with a
              signing secret configured: a delivery carrying Standard Webhooks headers must
              verify over the raw body (``signing.verify``; a bad signature never falls back
              to the token); an unsigned one falls back to the path token unless the vendor is
              in ``signed_only``. Instantly (and Smartlead without signing) send no signature,
              so the webhook URL carries a long random path token per vendor. Not configured =
              rejected (fail closed).                                  -> ``rejected``
3. test       Smartlead ``is_test: true`` (``POST /webhook/{id}/test``) -> ``ignored``, before
              dedupe, routing or the CRM.
4. type       vendor event name -> kind. Smartlead's create-webhook enum (R4 2026-12-20) spells
              ``EMAIL_REPLY`` / ``EMAIL_BOUNCE``; the ``EMAIL_REPLIED`` / ``EMAIL_BOUNCED``
              spellings a community n8n node copied stay mapped. All five lemlist
              ``*Unsubscribed`` types are mapped; an unknown name is an ``alert``, never a
              silent fallback branch.
5. key        per-vendor event key: lemlist activity ``_id``; Smartlead ``event_id``, else the
              verified ``webhook-id`` (both stay the same across the sender's retries), else —
              like Instantly, which sends no id — derived from campaign + lead + kind +
              timestamp. The kind (not the raw name) is in the derived key, so a replay under
              the other spelling is still a duplicate.                 -> ``invalid``
6. age        older than ``max_age`` (default 24 h, as the lemlist Activepieces piece) ->
              ``stale``: sent to review, not dropped, because a replay after an outage
              (Smartlead ``retrigger-failed-events``, Instantly ``/resume``) is legitimately old.
7. dedupe     first sighting of the key wins (``SeenEvents.add``)    -> ``duplicate``
8. outcome    reply with text -> ``accepted``; reply without text -> ``needs_body`` (fetch it
              from the inbox API, never classify an empty body); vendor unsubscribe / bounce
              -> ``accepted`` with a direct class; label changes -> ``label_only`` (context);
              sender-health events -> ``alert``; replies the vendor could not tie to a lead
              (Smartlead ``UNTRACKED_REPLIES``) -> ``alert`` for review; sends / opens /
              clicks -> ``ignored``.

Payload field names come from integration packages, not vendor docs (vendor doc sites were
unreachable from the run environment, research R4 2026-11-05 and 2026-11-13). Fields that no
opened sample shows (reply text for every vendor, Instantly's lead e-mail) are looked up from
the candidate lists in ``FIELDS``; send one real event per vendor and check them before use.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import sqlite3
import threading
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol
from urllib.parse import unquote

from . import signing
from .classify import classify
from .models import BounceKind, Channel, Classification, InboundReply, ReplyClass
from .routing import RoutingDecision, RoutingPolicy, route


class EventKind(StrEnum):
    REPLY = "reply"
    BOUNCE = "bounce"
    UNSUBSCRIBE = "unsubscribe"
    LABEL = "label"  # vendor's interest / category label: context, never a class
    SENDER_ALERT = "sender_alert"  # mailbox / account health, not about a lead
    REVIEW = "review"  # a human must look (e.g. a reply the vendor could not tie to a lead)
    IGNORED = "ignored"  # sends, opens, clicks


class IntakeOutcome(StrEnum):
    ACCEPTED = "accepted"
    NEEDS_BODY = "needs_body"
    LABEL_ONLY = "label_only"
    IGNORED = "ignored"
    DUPLICATE = "duplicate"
    STALE = "stale"
    ALERT = "alert"
    REJECTED = "rejected"
    INVALID = "invalid"


SMARTLEAD_EVENTS: dict[str, EventKind] = {
    "EMAIL_REPLY": EventKind.REPLY,
    "EMAIL_REPLIED": EventKind.REPLY,
    "LEAD_UNSUBSCRIBED": EventKind.UNSUBSCRIBE,
    "EMAIL_UNSUBSCRIBED": EventKind.UNSUBSCRIBE,
    "EMAIL_BOUNCE": EventKind.BOUNCE,  # create-webhook enum spelling (R4 2026-12-20)
    "EMAIL_BOUNCED": EventKind.BOUNCE,
    "LEAD_CATEGORY_UPDATED": EventKind.LABEL,
    "EMAIL_ACCOUNT_DISCONNECTED": EventKind.SENDER_ALERT,
    "LINKEDIN_DISCONNECTED": EventKind.SENDER_ALERT,
    "UNTRACKED_REPLIES": EventKind.REVIEW,
    "EMAIL_SENT": EventKind.IGNORED,
    "FIRST_EMAIL_SENT": EventKind.IGNORED,
    "MANUAL_REPLY_SENT": EventKind.IGNORED,
    "MANUAL_STEP_REACHED": EventKind.IGNORED,
    "CAMPAIGN_STATUS_CHANGED": EventKind.IGNORED,
    "EMAIL_OPEN": EventKind.IGNORED,
    "EMAIL_OPENED": EventKind.IGNORED,
    "EMAIL_LINK_CLICK": EventKind.IGNORED,
    "EMAIL_CLICKED": EventKind.IGNORED,
}

INSTANTLY_EVENTS: dict[str, EventKind] = {
    "reply_received": EventKind.REPLY,
    "email_bounced": EventKind.BOUNCE,
    "email_unsubscribed": EventKind.UNSUBSCRIBE,
    "lead_interested": EventKind.LABEL,
    "email_sent": EventKind.IGNORED,
    "email_opened": EventKind.IGNORED,
    "link_clicked": EventKind.IGNORED,
    "campaign_completed": EventKind.IGNORED,
}

LEMLIST_UNSUBSCRIBE_TYPES = (
    "emailsUnsubscribed",
    "entityUnsubscribed",
    "variableUnsubscribed",
    "apiUnsubscribed",
    "manualUnsubscribed",
)

LEMLIST_EVENTS: dict[str, EventKind] = {
    "emailsReplied": EventKind.REPLY,
    "linkedinReplied": EventKind.REPLY,
    "whatsappReplied": EventKind.REPLY,
    "smsReplied": EventKind.REPLY,
    "emailsBounced": EventKind.BOUNCE,
    **dict.fromkeys(LEMLIST_UNSUBSCRIBE_TYPES, EventKind.UNSUBSCRIBE),
    "emailsInterested": EventKind.LABEL,
    "apiInterested": EventKind.LABEL,
    "manualNotInterested": EventKind.LABEL,
    "aircallInterested": EventKind.LABEL,
    "sendLimitReached": EventKind.SENDER_ALERT,
    "connectionIssue": EventKind.SENDER_ALERT,
    "customDomainErrors": EventKind.SENDER_ALERT,
    "lemwarmPaused": EventKind.SENDER_ALERT,
    "apiFailed": EventKind.SENDER_ALERT,
    "linkedinInviteAccepted": EventKind.IGNORED,
    "aircallEnded": EventKind.IGNORED,
}

EVENT_MAPS: dict[str, dict[str, EventKind]] = {
    "smartlead": SMARTLEAD_EVENTS,
    "instantly": INSTANTLY_EVENTS,
    "lemlist": LEMLIST_EVENTS,
}

# Event names: only those seen in an opened package or CLI (R4 2026-10-25 / 2026-11-05); any
# other name is an ``alert`` until someone adds it here from a real delivery.

# Candidate payload paths (dotted), first non-empty wins. "confirmed" = seen in an opened
# integration sample (R4 2026-11-05); the rest are guesses to check against a real event.
FIELDS: dict[str, dict[str, tuple[str, ...]]] = {
    "smartlead": {
        "event_type": ("event_type",),  # confirmed
        "event_id": ("event_id",),  # third-party schema (R4 2026-12-20)
        "campaign": ("campaign_id",),  # confirmed
        "lead": ("sl_email_lead_id",),  # confirmed
        "email": ("to_email", "sl_lead_email"),  # to_email confirmed (the lead)
        "timestamp": ("event_timestamp",),  # confirmed
        "subject": ("subject",),  # confirmed
        "body": ("reply_message.text", "reply_body", "preview_text"),  # unconfirmed
        "label": ("lead_category.new_name", "category"),  # unconfirmed
    },
    "instantly": {
        "event_type": ("event_type",),  # confirmed
        "campaign": ("campaign_id",),  # confirmed
        "email": ("lead_email", "email"),  # unconfirmed
        "timestamp": ("timestamp",),  # confirmed
        "subject": ("reply_subject", "subject"),  # unconfirmed
        "body": ("reply_text", "reply_text_snippet", "body.text"),  # unconfirmed
        "label": ("event_type",),
    },
    "lemlist": {
        "event_type": ("type",),  # confirmed
        "id": ("_id",),  # confirmed
        "campaign": ("campaignId",),  # confirmed
        "email": ("leadEmail",),  # confirmed
        "linkedin": ("linkedinUrl", "leadLinkedinUrl"),  # unconfirmed
        "timestamp": ("createdAt",),  # confirmed
        "subject": ("subject",),  # confirmed
        "body": ("text", "messagePreview", "message"),  # unconfirmed
        "label": ("type",),
    },
}


@dataclass(frozen=True)
class IntakeConfig:
    lemlist_secret: str | None = None
    path_tokens: Mapping[str, str] = field(default_factory=dict)  # vendor -> URL token
    # vendor -> ``whsec_`` secrets (several while rotating); only Smartlead signs today
    signing_secrets: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    # vendors whose unsigned deliveries are refused even with a right path token: add a vendor
    # once every one of its webhooks has signing on (``/webhook/{id}/test`` -> ``signed``)
    signed_only: frozenset[str] = frozenset()
    max_age: timedelta = timedelta(hours=24)
    max_future_skew: timedelta = timedelta(minutes=5)


@dataclass(frozen=True)
class VendorEvent:
    vendor: str
    event_type: str
    kind: EventKind
    event_key: str | None = None
    occurred_at: datetime | None = None
    channel: Channel | None = Channel.EMAIL
    person_email: str | None = None
    person_linkedin_url: str | None = None
    campaign_id: str | None = None
    subject: str = ""
    body_text: str = ""
    vendor_label: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)  # secret already stripped


@dataclass(frozen=True)
class IntakeResult:
    outcome: IntakeOutcome
    reason: str
    event: VendorEvent | None = None


class SeenEvents(Protocol):
    def add(self, key: str) -> bool:
        """Record ``key``; True only for its first sighting."""

    def release(self, key: str) -> None:
        """Forget ``key`` so a replay is processed again (call when downstream failed)."""


class MemorySeenEvents:
    """In-process store; keeps the newest ``max_keys`` keys (None = unbounded)."""

    def __init__(self, max_keys: int | None = None) -> None:
        self._keys: OrderedDict[str, None] = OrderedDict()
        self._max = max_keys
        self._lock = threading.Lock()

    def add(self, key: str) -> bool:
        with self._lock:
            if key in self._keys:
                return False
            self._keys[key] = None
            if self._max is not None and len(self._keys) > self._max:
                self._keys.popitem(last=False)
            return True

    def release(self, key: str) -> None:
        with self._lock:
            self._keys.pop(key, None)


class SqliteSeenEvents:
    """Key store shared by every process that opens the same file (unique key + INSERT OR
    IGNORE, so two workers receiving the same replay cannot both win)."""

    def __init__(self, path: str) -> None:
        self._path = path
        with self._connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS seen_events "
                "(event_key TEXT PRIMARY KEY, first_seen TEXT NOT NULL)"
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path, timeout=30)

    def add(self, key: str) -> bool:
        db = self._connect()
        try:
            with db:
                cur = db.execute(
                    "INSERT OR IGNORE INTO seen_events (event_key, first_seen) VALUES (?, ?)",
                    (key, datetime.now(UTC).isoformat()),
                )
            return cur.rowcount == 1
        finally:
            db.close()

    def release(self, key: str) -> None:
        db = self._connect()
        try:
            with db:
                db.execute("DELETE FROM seen_events WHERE event_key = ?", (key,))
        finally:
            db.close()


def _get(payload: Mapping[str, Any], path: str) -> Any:
    value: Any = payload
    for part in path.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return None
        value = value[part]
    return value


def _first(payload: Mapping[str, Any], vendor: str, name: str) -> str | None:
    for path in FIELDS[vendor].get(name, ()):
        value = _get(payload, path)
        if value is None or isinstance(value, Mapping | list | bool):
            continue
        text = str(value).strip()
        if text:
            return text
    return None


def parse_timestamp(value: Any) -> datetime | None:
    """ISO 8601 (``Z`` allowed) or epoch seconds / milliseconds. Naive ISO -> UTC."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        seconds = value / 1000 if value > 10**11 else value
        try:
            return datetime.fromtimestamp(seconds, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return parse_timestamp(int(text))
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _iso(ts: datetime) -> str:
    return ts.astimezone(UTC).isoformat(timespec="milliseconds")


def _authenticate(
    vendor: str,
    payload: dict[str, Any],
    path_token: str | None,
    config: IntakeConfig,
    signed: signing.Verified | str | None = None,
) -> str | None:
    """Return a rejection reason, or None when authentic. Strips lemlist's secret.

    ``signed`` is the outcome of the signature check (None = the delivery carried no
    signature headers or the vendor has no signing secret)."""
    if vendor == "lemlist":
        expected = config.lemlist_secret
        supplied = payload.pop("secret", None)
        if not expected:
            return "lemlist secret not configured: refusing unauthenticated events"
        if not isinstance(supplied, str) or not hmac.compare_digest(
            supplied.encode(), expected.encode()
        ):
            return "lemlist secret missing or wrong"
        return None
    if isinstance(signed, signing.Verified):
        return None
    if isinstance(signed, str):
        return f"{vendor} signature rejected: {signed}"
    if vendor in config.signed_only:
        return f"{vendor} delivery is unsigned but signed deliveries are required"
    expected = config.path_tokens.get(vendor)
    if not expected:
        return f"{vendor} path token not configured: refusing unauthenticated events"
    if not path_token or not hmac.compare_digest(path_token.encode(), expected.encode()):
        return f"{vendor} path token missing or wrong"
    return None


def _event_key(
    vendor: str,
    payload: Mapping[str, Any],
    kind: EventKind,
    ts: datetime,
    msg_id: str | None = None,
) -> str:
    if vendor == "lemlist":
        activity = _first(payload, vendor, "id")
        return f"lemlist:{activity}" if activity else ""
    if vendor == "smartlead":
        event_id = _first(payload, vendor, "event_id")
        if event_id:
            return f"smartlead:event:{event_id}"
        if msg_id:
            return f"smartlead:msg:{msg_id}"
    campaign = _first(payload, vendor, "campaign")
    if vendor == "smartlead":
        lead = _first(payload, vendor, "lead")
    else:
        lead = (_first(payload, vendor, "email") or "").lower() or None
    if not campaign or not lead:
        return ""
    return f"{vendor}:{campaign}:{lead}:{kind}:{_iso(ts)}"


def intake(
    vendor: str,
    body: Any,
    *,
    now: datetime,
    config: IntakeConfig,
    seen: SeenEvents,
    path_token: str | None = None,
    headers: Mapping[str, str] | None = None,
    raw_body: bytes | None = None,
) -> IntakeResult:
    """``headers`` / ``raw_body`` are the HTTP request's, needed only for signed vendors: the
    signature covers the body bytes exactly as received, so pass them, not re-dumped JSON."""
    vendor = vendor.strip().lower()
    if vendor not in EVENT_MAPS:
        return IntakeResult(IntakeOutcome.INVALID, f"unknown vendor {vendor!r}")
    if not isinstance(body, Mapping):
        return IntakeResult(IntakeOutcome.INVALID, "body is not a JSON object")
    payload = dict(body)

    signed: signing.Verified | str | None = None
    secrets = config.signing_secrets.get(vendor, ())
    if secrets and headers is not None and signing.has_signature_headers(headers):
        if raw_body is None:
            signed = "raw body not passed: the signature cannot be checked"
        else:
            signed = signing.verify(secrets, headers, raw_body, now=now)
    rejected = _authenticate(vendor, payload, path_token, config, signed)
    if rejected:
        return IntakeResult(IntakeOutcome.REJECTED, rejected)
    if vendor == "smartlead" and payload.get("is_test") is True:
        return IntakeResult(IntakeOutcome.IGNORED, "smartlead test event (is_test): not routed")

    event_type = _first(payload, vendor, "event_type") or ""
    kind = EVENT_MAPS[vendor].get(event_type)
    if kind is None:
        return IntakeResult(
            IntakeOutcome.ALERT,
            f"unknown {vendor} event type {event_type!r}: add it to the event map",
        )
    if kind is EventKind.IGNORED:
        return IntakeResult(IntakeOutcome.IGNORED, f"{vendor} {event_type} is not a reply event")

    occurred = parse_timestamp(_get(payload, FIELDS[vendor]["timestamp"][0]))
    if occurred is None:
        return IntakeResult(IntakeOutcome.INVALID, f"{vendor} {event_type}: no readable timestamp")
    msg_id = signed.msg_id if isinstance(signed, signing.Verified) else None
    key = _event_key(vendor, payload, kind, occurred, msg_id)
    if not key:
        return IntakeResult(
            IntakeOutcome.INVALID, f"{vendor} {event_type}: fields for the event key missing"
        )

    channel: Channel | None = Channel.EMAIL
    if event_type == "linkedinReplied":
        channel = Channel.LINKEDIN
    elif event_type in ("whatsappReplied", "smsReplied"):
        channel = None
    email = _first(payload, vendor, "email")
    event = VendorEvent(
        vendor=vendor,
        event_type=event_type,
        kind=kind,
        event_key=key,
        occurred_at=occurred,
        channel=channel,
        person_email=email.lower() if email else None,
        person_linkedin_url=_first(payload, vendor, "linkedin"),
        campaign_id=_first(payload, vendor, "campaign"),
        subject=_first(payload, vendor, "subject") or "",
        body_text=_first(payload, vendor, "body") or "",
        vendor_label=_first(payload, vendor, "label") if kind is EventKind.LABEL else None,
        payload=payload,
    )

    return _finish(event, now=now, config=config, seen=seen)


def _finish(
    event: VendorEvent, *, now: datetime, config: IntakeConfig, seen: SeenEvents
) -> IntakeResult:
    """Shared tail for every vendor: age -> person key -> dedupe -> outcome by kind."""
    kind, key, vendor, event_type = (
        event.kind,
        event.event_key or "",
        event.vendor,
        event.event_type,
    )
    if event.occurred_at is None:
        return IntakeResult(IntakeOutcome.INVALID, "event has no timestamp", event)
    age = now - event.occurred_at
    if age > config.max_age:
        return IntakeResult(
            IntakeOutcome.STALE,
            f"event is {age} old (> {config.max_age}): review it, it may be a replay",
            event,
        )
    if -age > config.max_future_skew:
        return IntakeResult(IntakeOutcome.STALE, "event timestamp is in the future", event)

    about_a_person = kind in (EventKind.REPLY, EventKind.BOUNCE, EventKind.UNSUBSCRIBE)
    if about_a_person and event.person_email is None and event.person_linkedin_url is None:
        return IntakeResult(IntakeOutcome.INVALID, "no person key (email / LinkedIn URL)", event)

    if not seen.add(key):
        return IntakeResult(IntakeOutcome.DUPLICATE, f"event {key} already processed", event)

    if kind is EventKind.SENDER_ALERT:
        return IntakeResult(IntakeOutcome.ALERT, f"sender health: {vendor} {event_type}", event)
    if kind is EventKind.REVIEW:
        return IntakeResult(
            IntakeOutcome.ALERT, f"{vendor} {event_type}: not tied to a lead, review by hand", event
        )
    if kind is EventKind.LABEL:
        return IntakeResult(
            IntakeOutcome.LABEL_ONLY,
            "vendor label is context only: the lab classifies the reply message itself",
            event,
        )
    if kind is EventKind.REPLY:
        if event.channel is None:
            return IntakeResult(
                IntakeOutcome.ALERT, f"{event_type}: channel not supported, route by hand", event
            )
        if not event.body_text:
            return IntakeResult(
                IntakeOutcome.NEEDS_BODY,
                "reply text not in the payload: fetch it from the inbox API, then classify",
                event,
            )
    return IntakeResult(IntakeOutcome.ACCEPTED, f"{vendor} {event_type}", event)


# --- LinkedIn tools ------------------------------------------------------------------------
# HeyReach and Aimfox webhook payload fields are not documented in any package opened (R5
# 2026-10-26 / 2026-11-06, re-checked 2026-11-13), so the n8n flow maps each delivery into
# this envelope with a Set node and the lab works on the envelope only:
#   event_type, profile_url, message_text, message_at, campaign_id (optional)
# Neither vendor signs deliveries; a token is required either in the URL path or (HeyReach)
# in a custom header configured on the webhook (``customHeaders``, per a third-party
# plugin's schema; read the webhook back with includeCustomHeaders to confirm it was kept).

HEYREACH_EVENTS: dict[str, EventKind] = {
    "MESSAGE_REPLY_RECEIVED": EventKind.REPLY,  # first reply (label; not confirmed in docs)
    "EVERY_MESSAGE_REPLY_RECEIVED": EventKind.REPLY,  # every reply
    "INMAIL_REPLY_RECEIVED": EventKind.REPLY,
    "LEAD_TAG_UPDATED": EventKind.LABEL,
    "CONNECTION_REQUEST_SENT": EventKind.IGNORED,
    "CONNECTION_REQUEST_ACCEPTED": EventKind.IGNORED,
    "MESSAGE_SENT": EventKind.IGNORED,
    "INMAIL_SENT": EventKind.IGNORED,
    "FOLLOW_SENT": EventKind.IGNORED,
    "LIKED_POST": EventKind.IGNORED,
    "VIEWED_PROFILE": EventKind.IGNORED,
    "CAMPAIGN_COMPLETED": EventKind.IGNORED,
}

AIMFOX_EVENTS: dict[str, EventKind] = {
    "reply": EventKind.REPLY,
    "new_reply": EventKind.REPLY,
    "campaign_reply": EventKind.REPLY,
    "inmail_reply": EventKind.REPLY,
    "account_logged_out": EventKind.SENDER_ALERT,  # the sequence stops silently otherwise
    "account_logged_in": EventKind.IGNORED,
    "connect": EventKind.IGNORED,
    "accepted": EventKind.IGNORED,
    "view": EventKind.IGNORED,
    "campaign_ended": EventKind.IGNORED,
}

LINKEDIN_EVENT_MAPS: dict[str, dict[str, EventKind]] = {
    "heyreach": HEYREACH_EVENTS,
    "aimfox": AIMFOX_EVENTS,
}


def normalize_profile_url(url: str) -> str | None:
    """``http(s)://(www.)linkedin.com/in/<slug>/?query`` -> ``https://www.linkedin.com/in/<slug>``.
    Anything that is not a /in/ profile URL -> None (no key, never a guess)."""
    m = re.match(
        r"^(?:https?://)?(?:[a-z]{2,3}\.|www\.)?linkedin\.com/in/([^/?#\s]+)",
        url.strip(),
        re.IGNORECASE,
    )
    if not m:
        return None
    return f"https://www.linkedin.com/in/{unquote(m.group(1)).lower()}"


def _text_fingerprint(text: str) -> str:
    folded = " ".join(text.split()).casefold()
    return hashlib.sha256(folded.encode()).hexdigest()[:16]


def linkedin_intake(
    vendor: str,
    envelope: Any,
    *,
    now: datetime,
    config: IntakeConfig,
    seen: SeenEvents,
    token: str | None = None,
) -> IntakeResult:
    """Same outcomes as ``intake``. The reply key is content-based — vendor + profile +
    message text + message time, **without** the event type — so HeyReach's first-reply and
    every-reply events (or Aimfox's reply / new_reply / campaign_reply) for one message are
    processed once when both are subscribed."""
    vendor = vendor.strip().lower()
    if vendor not in LINKEDIN_EVENT_MAPS:
        return IntakeResult(IntakeOutcome.INVALID, f"unknown LinkedIn vendor {vendor!r}")
    if not isinstance(envelope, Mapping):
        return IntakeResult(IntakeOutcome.INVALID, "envelope is not a JSON object")
    payload = dict(envelope)
    rejected = _authenticate(vendor, payload, token, config)
    if rejected:
        return IntakeResult(IntakeOutcome.REJECTED, rejected)

    event_type = str(payload.get("event_type") or "").strip()
    kind = LINKEDIN_EVENT_MAPS[vendor].get(event_type)
    if kind is None:
        return IntakeResult(
            IntakeOutcome.ALERT,
            f"unknown {vendor} event type {event_type!r}: add it to the event map",
        )
    if kind is EventKind.IGNORED:
        return IntakeResult(IntakeOutcome.IGNORED, f"{vendor} {event_type} is not a reply event")

    occurred = parse_timestamp(payload.get("message_at"))
    if occurred is None:
        return IntakeResult(IntakeOutcome.INVALID, f"{vendor} {event_type}: no readable message_at")
    raw_url = str(payload.get("profile_url") or "")
    profile = normalize_profile_url(raw_url) if raw_url else None
    text = str(payload.get("message_text") or "").strip()
    campaign = str(payload.get("campaign_id") or "").strip() or None

    if kind is EventKind.REPLY:
        if profile is None:
            return IntakeResult(
                IntakeOutcome.INVALID, f"{vendor} {event_type}: no LinkedIn /in/ profile URL"
            )
        content = _text_fingerprint(text) if text else "no-text"
        key = f"{vendor}:reply:{profile}:{content}:{_iso(occurred)}"
    else:
        # Sender alerts and labels: one per (type, subject, minute) - no message to hash.
        subject = profile or str(payload.get("sender_account") or "") or "-"
        key = f"{vendor}:{event_type}:{subject}:{_iso(occurred.replace(second=0, microsecond=0))}"

    event = VendorEvent(
        vendor=vendor,
        event_type=event_type,
        kind=kind,
        event_key=key,
        occurred_at=occurred,
        channel=Channel.LINKEDIN,
        person_linkedin_url=profile,
        campaign_id=campaign,
        body_text=text,
        vendor_label=event_type if kind is EventKind.LABEL else None,
        payload=payload,
    )
    return _finish(event, now=now, config=config, seen=seen)


def to_reply(event: VendorEvent, body_text: str | None = None) -> InboundReply:
    """The deduped event as the classifier's input; ``body_text`` fills a ``needs_body`` event."""
    return InboundReply(
        channel=event.channel or Channel.EMAIL,
        received_at=event.occurred_at or datetime.now(UTC),
        body_text=body_text if body_text is not None else event.body_text,
        subject=event.subject,
        vendor=event.vendor,
        person_email=event.person_email,
        person_linkedin_url=event.person_linkedin_url,
    )


def classify_event(event: VendorEvent, body_text: str | None = None) -> Classification:
    """Vendor unsubscribe / bounce events are decided by the event itself; replies by text."""
    if event.kind is EventKind.UNSUBSCRIBE:
        return Classification(
            ReplyClass.UNSUBSCRIBE, rule=f"vendor_event:{event.event_type}", evidence=event.vendor
        )
    if event.kind is EventKind.BOUNCE:
        # The vendor says "bounced" but not whether it was permanent: unknown, never hard.
        return Classification(
            ReplyClass.BOUNCE,
            rule=f"vendor_event:{event.event_type}",
            evidence=event.vendor,
            bounce_kind=BounceKind.UNKNOWN,
        )
    if event.kind is EventKind.REPLY:
        return classify(to_reply(event, body_text))
    raise ValueError(f"{event.kind} events are not classified")


def handle(
    result: IntakeResult,
    policy: RoutingPolicy | None = None,
    body_text: str | None = None,
) -> RoutingDecision | None:
    """intake -> classify -> route for accepted events (and ``needs_body`` once the text is
    supplied); None for every other outcome, which the caller routes by ``outcome``."""
    event = result.event
    if event is None:
        return None
    filled = result.outcome is IntakeOutcome.NEEDS_BODY and bool(body_text)
    if result.outcome is not IntakeOutcome.ACCEPTED and not filled:
        return None
    reply = to_reply(event, body_text)
    return route(reply, classify_event(event, body_text), policy or RoutingPolicy())
