"""Aircall AI Voice Agent provider: 202 queued, 409 = already queued, unknown re-sent safely."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from calls import EngagementEvent, Lead, TaskEngine
from calls.aircall import AircallQueueClient, HttpResponse, TransportError, basic_auth
from calls.aircall_voice import AircallVoiceProvider
from calls.voice import LookupUnsupported, VoiceCallRequest, VoiceDispatcher

T0 = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)  # Monday 10:00 London
UK = "+442079460001"
BASE = "https://api.aircall.io/v1"


class FakeAgentEndpoint:
    """POST /outbound-calls/agents/{id}: 202 PENDING, 409 on a reused key; scripted faults.
    A `lost_after_send` fault queues the call and then drops the answer (timeout)."""

    def __init__(self, script=None):
        self.script = list(script or [])
        self.keys: dict[str, str] = {}
        self.calls = []

    def send(self, call):
        self.calls.append(call)
        assert call.method == "POST"
        assert call.url == f"{BASE}/outbound-calls/agents/agent%2F1"
        assert call.headers["Authorization"].startswith("Basic ")
        step = self.script.pop(0) if self.script else None
        if step == "never_left":
            raise TransportError("refused", reached_vendor=False)
        if isinstance(step, HttpResponse):
            return step
        key = call.json["idempotency_key"]
        if key in self.keys:
            return HttpResponse(409, {"message": "idempotency key already used"})
        self.keys[key] = f"req-{len(self.keys) + 1}"
        if step == "lost_after_send":
            raise TransportError("read timeout")
        body = {"id": self.keys[key], "idempotency_key": key, "status": "PENDING"}
        return HttpResponse(202, {**body, "virtual_agent_id": "agent/1"})


def _provider(endpoint, now=T0):
    client = AircallQueueClient(
        endpoint,
        basic_auth("id", "token"),
        sleep=lambda s: None,
        clock=lambda: 0.0,
        now=lambda: now,
    )
    return AircallVoiceProvider(client)


def _request(**kw):
    base = {
        "idempotency_key": "vc_1",
        "task_id": "ct_1",
        "lead_id": "lead-1",
        "phone": UK,
        "agent_id": "agent/1",
        "expires_at": T0 + timedelta(minutes=30),
    }
    return VoiceCallRequest(**{**base, **kw})


def test_body_and_202_pending_is_accepted():
    endpoint = FakeAgentEndpoint()
    result = _provider(endpoint).create_call(_request(context={"first_name": "Ada"}))
    assert (result.status, result.provider_call_id, result.provider_status) == (
        "accepted",
        "req-1",
        "PENDING",
    )
    assert endpoint.calls[0].json == {
        "contact_phone": UK,
        "idempotency_key": "vc_1",
        "expiration_seconds": 1800,
        "context": {"first_name": "Ada"},
    }


def test_expiration_is_clamped_to_aircall_range():
    p = _provider(FakeAgentEndpoint())
    assert p.body(_request(expires_at=T0 + timedelta(seconds=10)))["expiration_seconds"] == 60
    assert p.body(_request(expires_at=T0 + timedelta(days=3)))["expiration_seconds"] == 86_400


def test_reused_key_is_duplicate_not_error():
    endpoint = FakeAgentEndpoint()
    p = _provider(endpoint)
    p.create_call(_request())
    assert p.create_call(_request()).status == "duplicate"


@pytest.mark.parametrize(
    "response, expected",
    [
        (HttpResponse(422, {"message": "missing context variable first_name"}), "rejected"),
        (HttpResponse(404, {"error": "agent not found"}), "rejected"),
        (HttpResponse(302, None, {"Location": "https://example.example/"}), "rejected"),
        (HttpResponse(503, None), "unknown"),
        (HttpResponse(202, {"status": "PENDING"}), "unknown"),  # no request id
    ],
)
def test_answers_map_onto_create_status(response, expected):
    result = _provider(FakeAgentEndpoint([response])).create_call(_request())
    assert result.status == expected
    if expected == "rejected" and response.status == 422:
        assert "first_name" in result.detail


def test_429_is_retried_and_a_long_wait_is_unknown():
    endpoint = FakeAgentEndpoint([HttpResponse(429, None, {"Retry-After": "2"})])
    assert _provider(endpoint).create_call(_request()).status == "accepted"
    endpoint = FakeAgentEndpoint([HttpResponse(429, None, {"Retry-After": "600"})])
    result = _provider(endpoint).create_call(_request())
    assert (result.status, result.http_status) == ("unknown", 429)
    assert endpoint.keys == {}


def test_request_that_never_left_is_retried_inline():
    endpoint = FakeAgentEndpoint(["never_left"])
    assert _provider(endpoint).create_call(_request()).status == "accepted"
    assert len(endpoint.calls) == 2


def test_datetime_in_context_needs_timezone_before_anything_is_sent():
    endpoint = FakeAgentEndpoint()
    p = _provider(endpoint)
    result = p.create_call(_request(context={"slot": "2026-12-08T14:00:00Z"}))
    assert result.status == "rejected"
    assert endpoint.calls == []
    ok = p.create_call(_request(context={"slot": "2026-12-08T14:00:00Z", "timezone": "UTC"}))
    assert ok.status == "accepted"


def test_lookup_is_unsupported():
    with pytest.raises(LookupUnsupported):
        _provider(FakeAgentEndpoint()).lookup("vc_1")


def test_dispatcher_timeout_after_send_then_resend_rings_once():
    engine = TaskEngine()
    event = EngagementEvent("instantly", "ev-1", "lead-1", "reply", T0, reply_class="interested")
    task = engine.ingest(event, Lead("lead-1", phone=UK, owner_rep="rep-a")).task
    endpoint = FakeAgentEndpoint(["lost_after_send"])
    d = VoiceDispatcher(_provider(endpoint), "agent/1", stop_reason=engine.stop_reason)
    assert d.dispatch(task, T0).action == "outcome_unknown"
    retry = d.dispatch(task, T0 + timedelta(minutes=1))
    assert (retry.action, retry.attempt.state) == ("created", "queued")
    assert len(endpoint.keys) == 1  # one queued call at Aircall, the re-send got 409
    assert [c.json["idempotency_key"] for c in endpoint.calls] == [
        retry.attempt.idempotency_key
    ] * 2
