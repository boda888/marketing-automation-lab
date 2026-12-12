"""Aircall AI Voice Agent as a `VoiceProvider`: queue an outbound agent call by the lab's key.

Endpoint as the `aircall-api` 2.1.0 client calls it (`AIVoiceAgentResource.
trigger_outbound_call`, `OutboundCallRequest`; read 2026-12-03 and again 2026-12-12 — not
run against a live account, developer.aircall.io and support.aircall.io do not resolve from
the build environment):

    POST /v1/outbound-calls/agents/{agent_id}
    {contact_phone (E.164), idempotency_key (required), context?, expiration_seconds?}
    -> 202 {id, idempotency_key, status: PENDING, virtual_agent_id}
    reusing an idempotency key -> 409

- The key is required and a reuse is refused, so the key is **native**: re-sending the
  same attempt after a timeout or 5xx cannot ring the lead twice (409 = already queued).
- `expiration_seconds` (60..86,400; Aircall's default 3,600) is how long Aircall keeps
  trying while its concurrency cap (5 agent calls per company, 1 per agent number) is
  reached. It is sent as the seconds left until the dispatcher's `expires_at` (the end of
  the lead's calling window), clamped to that range.
- Every `{{variable}}` in the agent's first message and voicemail needs a `context` key or
  the call is rejected (a 4xx -> `rejected`, never retried); an ISO-8601 datetime in
  `context` needs a `timezone` key too (checked here, before anything is sent).
- The 2.1.0 client has no endpoint to read an outbound request back, so `lookup` is
  unsupported; with a native key the dispatcher never needs it.
- The 202 `id` is the outbound *request* id, not an Aircall call id: the
  `ai_voice_agent.*` webhooks carry `call_id` and `external_caller_number`, so joining a
  call back to the attempt goes through the number, as with the Power Dialer.

HTTP, auth, pacing and the retry table are `AircallQueueClient.request`: a POST is retried
on 429 and when it surely never left; a 5xx or a timeout after sending is `unknown`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from urllib.parse import quote

from calls.aircall import AircallQueueClient, RateLimited
from calls.voice import CreateResult, LookupUnsupported, VoiceCallRequest

MIN_EXPIRATION, MAX_EXPIRATION = 60, 86_400


def _looks_like_datetime(value: str) -> bool:
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return "T" in value


@dataclass
class AircallVoiceProvider:
    client: AircallQueueClient
    name: str = "aircall_ai_voice"
    native_idempotency: bool = True

    def body(self, request: VoiceCallRequest) -> dict:
        seconds = int((request.expires_at - self.client.now()).total_seconds())
        body: dict = {
            "contact_phone": request.phone,
            "idempotency_key": request.idempotency_key,
            "expiration_seconds": max(MIN_EXPIRATION, min(MAX_EXPIRATION, seconds)),
        }
        if request.context:
            body["context"] = dict(request.context)
        return body

    def create_call(self, request: VoiceCallRequest) -> CreateResult:
        context = request.context or {}
        if "timezone" not in context and any(
            isinstance(v, str) and _looks_like_datetime(v) for v in context.values()
        ):
            return CreateResult("rejected", detail="context has a datetime but no timezone key")
        url = f"{self.client.base_url}/outbound-calls/agents/{quote(request.agent_id, safe='')}"
        try:
            res = self.client.request("POST", url, self.body(request))
        except RateLimited as exc:  # nothing sent past the 429: the same key is safe later
            return CreateResult("unknown", http_status=429, detail=str(exc))
        if res.http_status == 409:
            return CreateResult("duplicate", http_status=409, detail="idempotency key reused")
        if res.status == "ok":
            body = res.body if isinstance(res.body, dict) else {}
            request_id = body.get("id")
            if not isinstance(request_id, str | int) or isinstance(request_id, bool):
                return CreateResult("unknown", http_status=res.http_status, detail="no request id")
            status = body.get("status")
            return CreateResult(
                "accepted",
                str(request_id),
                status if isinstance(status, str) else None,
                res.http_status,
            )
        if res.status == "unknown" or res.http_status in (None, 429):
            return CreateResult("unknown", http_status=res.http_status, detail=res.detail)
        return CreateResult("rejected", http_status=res.http_status, detail=_message(res.body))

    def lookup(self, idempotency_key: str) -> CreateResult | None:
        raise LookupUnsupported("Aircall has no read-back of an outbound agent request")


def _message(body: object) -> str:
    if isinstance(body, dict):
        for key in ("message", "error", "troubleshoot"):
            if isinstance(body.get(key), str):
                return body[key][:200]
    return "rejected"


__all__ = ["AircallVoiceProvider"]
