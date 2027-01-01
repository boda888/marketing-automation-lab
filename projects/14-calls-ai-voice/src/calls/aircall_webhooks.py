"""Aircall webhook health: notice that Aircall switched the intake off, and turn it back on.

Aircall retries a failing delivery (non-2xx or > 5 s) up to 50 times, then **disables the
webhook**; a success within ~12 h re-enables it, after that it stays off until
`PUT /v1/webhooks/{id}` sets `active: true` (research R6 2026-12-22, read from Hookdeck's
provider file and opendesk's contract, both quoting the reference). A disabled intake is a
silent failure: no `call.tagged`, no `ai_voice_agent.*`, so tasks and e-mail holds wait
for dispositions that never come.

Endpoints, as the w6w Aircall app (MIT, read 2027-01-01) calls them — developer.aircall.io
was DNS-blocked from the build environment, nothing here ran against a live account:

- `GET /v1/webhooks?page=&per_page=` -> `{"webhooks": [{webhook_id, url, active, events,
  custom_name, token, ...}], "meta": {next_page_link, ...}}`; `per_page` is at most 50.
  With Basic auth the list is the whole company's set (CRM apps' hooks included);
- `PUT /v1/webhooks/{webhook_id}` `{active, events}` -> `{"webhook": {...}}`. **A PUT without
  `events` re-subscribes the hook to every event type**, so a re-enable always sends the
  configured events list.

Rules of the check:

- every list row carries the hook's `token` — the shared secret the intake compares. It is
  dropped while parsing and never reaches a report or log;
- the lab's hook is found by its delivery URL (trailing `/` ignored). None -> `missing`
  (never created here: creating issues a new token the intake must be given); more than
  one -> `duplicate` (every event arrives twice);
- `active: false` -> `disabled`; with `apply` the hook is re-enabled with the configured
  events and the response is checked (`reenabled` only when the answer says active with
  exactly those events, else `not_confirmed`). A 5xx or timeout after the PUT is `unknown`:
  the next check reads the hook again;
- an active hook whose events differ from the configured list -> `events_drift` with the
  missing and extra names. Reported only: a missing event means lost dispositions, but
  someone changed the hook, and a human should see why before the list is overwritten;
- other hooks of the company that are disabled are listed by id only (another
  integration's problem, worth a look, never touched);
- a failed or rate-limited read -> `unread`, never "healthy".
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import quote, urlparse

from calls.aircall import AircallQueueClient, RateLimited

Kind = Literal[
    "ok", "missing", "duplicate", "disabled", "reenabled", "not_confirmed", "events_drift"
]
MAX_PER_PAGE = 50


@dataclass(frozen=True)
class Webhook:
    """One Aircall webhook without its token."""

    webhook_id: str
    url: str
    active: bool
    events: frozenset[str]
    custom_name: str | None = None


def _norm_url(url: str) -> str:
    return url.strip().rstrip("/")


@dataclass(frozen=True)
class ExpectedWebhook:
    """The lab's intake hook: where Aircall delivers and which events it must send."""

    url: str
    events: frozenset[str]

    def __post_init__(self) -> None:
        parsed = urlparse(self.url.strip())
        if parsed.scheme not in {"https", "http"} or not parsed.hostname:
            raise ValueError("expected webhook url must be an absolute http(s) URL")
        events = frozenset(e.strip() for e in self.events)
        if not events or "" in events:
            raise ValueError("expected webhook needs a non-empty events list without blanks")
        object.__setattr__(self, "events", events)

    @classmethod
    def parse(cls, url: str, events: str | Iterable[str]) -> ExpectedWebhook:
        """`events` as a list or a comma-separated string (the env form)."""
        if isinstance(events, str):
            events = [e for e in (p.strip() for p in events.split(",")) if e]
        return cls(url, frozenset(events))


def parse_webhook(item: Any) -> Webhook:
    """A list / PUT row -> `Webhook`. Raises ValueError on a row the check cannot trust."""
    if not isinstance(item, dict):
        raise ValueError("webhook row is not an object")
    wid, url, active, events = (item.get(k) for k in ("webhook_id", "url", "active", "events"))
    if not isinstance(wid, str) or not wid.strip():
        raise ValueError("webhook row has no webhook_id")
    if not isinstance(url, str) or not url.strip():
        raise ValueError(f"webhook {wid} has no url")
    if not isinstance(active, bool):
        raise ValueError(f"webhook {wid} has no boolean active")  # never guess "on"
    if not isinstance(events, list) or not all(isinstance(e, str) for e in events):
        raise ValueError(f"webhook {wid} has no events list")
    name = item.get("custom_name")
    return Webhook(
        wid.strip(), url.strip(), active, frozenset(events), name if isinstance(name, str) else None
    )


def read_webhooks(
    client: AircallQueueClient, *, per_page: int = MAX_PER_PAGE
) -> tuple[list[Webhook] | None, str]:
    """Every webhook of the company, or (None, reason). Follows `meta.next_page_link` on the
    same host only, up to the client's `max_pages`. Raises `RateLimited` like the client."""
    if not 1 <= per_page <= MAX_PER_PAGE:
        raise ValueError(f"per_page must be in [1, {MAX_PER_PAGE}]")
    host = urlparse(client.base_url).netloc
    url = f"{client.base_url}/webhooks?page=1&per_page={per_page}"
    hooks: dict[str, Webhook] = {}
    for _ in range(client.max_pages):
        res = client.request("GET", url)
        if res.status != "ok":
            return None, f"{res.http_status or ''} {res.detail}".strip()
        body = res.body if isinstance(res.body, dict) else {}
        items = body.get("webhooks")
        if not isinstance(items, list):
            return None, "response has no 'webhooks' list"
        try:
            for item in items:
                hook = parse_webhook(item)
                hooks[hook.webhook_id] = hook  # a row repeated across pages counts once
        except ValueError as exc:
            return None, f"malformed webhook: {exc}"
        meta = body.get("meta")
        nxt = meta.get("next_page_link") if isinstance(meta, dict) else None
        if not nxt:
            return list(hooks.values()), ""
        if urlparse(nxt).netloc != host:
            return None, "next_page_link on another host"
        url = nxt
    return None, f"more than {client.max_pages} pages"


@dataclass(frozen=True)
class Finding:
    kind: Kind
    webhook_id: str | None = None
    active: bool | None = None
    missing_events: tuple[str, ...] = ()
    extra_events: tuple[str, ...] = ()
    detail: str = ""

    def as_json(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "webhook_id": self.webhook_id,
            "active": self.active,
            "missing_events": list(self.missing_events),
            "extra_events": list(self.extra_events),
            "detail": self.detail,
        }


@dataclass
class WebhookCheck:
    status: Literal["checked", "unread"]
    mode: Literal["report", "apply"]
    findings: list[Finding] = field(default_factory=list)
    other_disabled: list[str] = field(default_factory=list)
    reason: str = ""

    @property
    def alert(self) -> bool:
        """True when a human should look: anything but one healthy hook, a re-enable
        included (the endpoint failed 50 times before Aircall turned it off)."""
        return self.status != "checked" or any(f.kind != "ok" for f in self.findings)

    def as_json(self) -> dict[str, Any]:
        return {
            "ok": not self.alert,
            "alert": self.alert,
            "status": self.status,
            "mode": self.mode,
            "findings": [f.as_json() for f in self.findings],
            "other_disabled": sorted(self.other_disabled),
            "reason": self.reason,
        }


def _reenable(client: AircallQueueClient, hook: Webhook, expected: ExpectedWebhook) -> Finding:
    url = f"{client.base_url}/webhooks/{quote(hook.webhook_id, safe='')}"
    events = sorted(expected.events)
    res = client.request("PUT", url, {"active": True, "events": events})
    if res.status != "ok":
        detail = f"re-enable {res.status}: {res.http_status or ''} {res.detail}".strip()
        return Finding("disabled", hook.webhook_id, False, detail=detail)
    body = res.body.get("webhook") if isinstance(res.body, dict) else None
    try:
        after = parse_webhook(body)
    except ValueError as exc:
        return Finding("not_confirmed", hook.webhook_id, None, detail=f"PUT answer: {exc}")
    if after.active and after.events == expected.events:
        return Finding("reenabled", hook.webhook_id, True, detail="active with configured events")
    return Finding(
        "not_confirmed",
        hook.webhook_id,
        after.active,
        tuple(sorted(expected.events - after.events)),
        tuple(sorted(after.events - expected.events)),
        "PUT answered but the hook is not active with the configured events",
    )


def check_webhooks(
    client: AircallQueueClient, expected: ExpectedWebhook, *, apply: bool = False
) -> WebhookCheck:
    """Read the company's webhooks and judge the lab's intake hook (rules in the module
    docstring). `apply` re-enables a disabled intake hook; nothing else is ever written."""
    mode: Literal["report", "apply"] = "apply" if apply else "report"
    try:
        hooks, reason = read_webhooks(client)
    except RateLimited as exc:
        return WebhookCheck("unread", mode, reason=f"rate limited for {exc.wait_seconds:.0f} s")
    if hooks is None:
        return WebhookCheck("unread", mode, reason=reason)
    target = _norm_url(expected.url)
    ours = sorted((h for h in hooks if _norm_url(h.url) == target), key=lambda h: h.webhook_id)
    check = WebhookCheck("checked", mode)
    check.other_disabled = [h.webhook_id for h in hooks if h not in ours and not h.active]
    if not ours:
        check.findings.append(Finding("missing", detail="no webhook delivers to the intake url"))
        return check
    if len(ours) > 1:
        ids = ", ".join(h.webhook_id for h in ours)
        check.findings.append(Finding("duplicate", detail=f"{len(ours)} hooks: {ids}"))
    try:
        for hook in ours:
            missing = tuple(sorted(expected.events - hook.events))
            extra = tuple(sorted(hook.events - expected.events))
            if not hook.active:
                if apply:
                    check.findings.append(_reenable(client, hook, expected))
                else:
                    check.findings.append(
                        Finding("disabled", hook.webhook_id, False, missing, extra)
                    )
            elif missing or extra:
                check.findings.append(
                    Finding("events_drift", hook.webhook_id, True, missing, extra)
                )
            else:
                check.findings.append(Finding("ok", hook.webhook_id, True))
    except RateLimited as exc:
        done = {f.webhook_id for f in check.findings}
        for hook in ours:
            if hook.webhook_id not in done:
                check.findings.append(
                    Finding("disabled", hook.webhook_id, False, detail="re-enable not attempted")
                )
        check.reason = f"rate limited for {exc.wait_seconds:.0f} s"
    return check


__all__ = [
    "ExpectedWebhook",
    "Finding",
    "Webhook",
    "WebhookCheck",
    "check_webhooks",
    "parse_webhook",
    "read_webhooks",
]
