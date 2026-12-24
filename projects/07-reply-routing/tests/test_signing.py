import base64
import json
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from replyrouting.api import ReplyService, app_from_env, create_app
from replyrouting.intake import IntakeConfig, IntakeOutcome, MemorySeenEvents, intake
from replyrouting.signing import (
    SigningConfigError,
    Verified,
    decode_secret,
    has_signature_headers,
    sign,
    verify,
)

# Published signing vector of the Standard Webhooks reference Python library (tests).
SPEC_KEY = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
SPEC_ID = "msg_p5jXN8AQM9LWM0D4loKWxJek"
SPEC_TS = 1614265330
SPEC_BODY = b'{"test": 2432232314}'
SPEC_SIG = "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="

NOW = datetime(2026, 12, 20, 17, 0, tzinfo=UTC)
SECRET = "whsec_" + base64.b64encode(b"k" * 32).decode()
OLD_SECRET = "whsec_" + base64.b64encode(b"o" * 32).decode()
TOKEN = "t0k3n-smartlead-0123456789abcdef"
EMAIL = "mara.olsen@northwind-freight.example"


def headers(body: bytes, secret=SECRET, msg_id="msg_2Xexample", ts=None, sig=None):
    ts = int(NOW.timestamp()) if ts is None else ts
    return {
        "Webhook-Id": msg_id,
        "Webhook-Timestamp": str(ts),
        "Webhook-Signature": sig or sign(secret, msg_id, ts, body),
    }


def event(**extra) -> dict:
    body = {
        "event_type": "EMAIL_REPLY",
        "event_id": "evt_01example",
        "campaign_id": 123456,
        "sl_email_lead_id": 987654,
        "to_email": EMAIL,
        "subject": "Re: lanes into Rotterdam",
        "event_timestamp": "2026-12-20T16:58:00.000Z",
        "reply_message": {"text": "Please remove me from your list."},
        "is_test": False,
    }
    body.update(extra)
    return body


def config(**kw) -> IntakeConfig:
    base = {"path_tokens": {"smartlead": TOKEN}, "signing_secrets": {"smartlead": (SECRET,)}}
    base.update(kw)
    return IntakeConfig(**base)


def run(body: dict, hdrs=None, raw=None, token=None, cfg=None, seen=None):
    raw = json.dumps(body).encode() if raw is None else raw
    return intake(
        "smartlead",
        body,
        now=NOW,
        config=cfg or config(),
        seen=seen or MemorySeenEvents(),
        path_token=token,
        headers=hdrs,
        raw_body=raw,
    )


# --- signing primitives ----------------------------------------------------------------------


def test_sign_matches_the_spec_reference_vector():
    assert sign(SPEC_KEY, SPEC_ID, SPEC_TS, SPEC_BODY) == SPEC_SIG


def test_verify_accepts_the_spec_vector_inside_the_window():
    now = datetime.fromtimestamp(SPEC_TS + 299, tz=UTC)
    hdrs = {"webhook-id": SPEC_ID, "webhook-timestamp": str(SPEC_TS), "webhook-signature": SPEC_SIG}
    assert verify([SPEC_KEY], hdrs, SPEC_BODY, now=now) == Verified(SPEC_ID, SPEC_TS)


@pytest.mark.parametrize("offset", [301, -301])
def test_timestamp_outside_300_s_is_rejected_both_ways(offset):
    now = datetime.fromtimestamp(SPEC_TS + offset, tz=UTC)
    hdrs = {"webhook-id": SPEC_ID, "webhook-timestamp": str(SPEC_TS), "webhook-signature": SPEC_SIG}
    assert isinstance(verify([SPEC_KEY], hdrs, SPEC_BODY, now=now), str)


def test_reserialised_body_does_not_verify():
    body = b'{"test":2432232314}'  # same JSON, different bytes
    hdrs = {"webhook-id": SPEC_ID, "webhook-timestamp": str(SPEC_TS), "webhook-signature": SPEC_SIG}
    now = datetime.fromtimestamp(SPEC_TS, tz=UTC)
    assert verify([SPEC_KEY], hdrs, body, now=now) == "no matching v1 signature"


def test_any_listed_signature_passes_and_unknown_versions_or_junk_are_skipped():
    body = b"{}"
    good = sign(SECRET, "m1", int(NOW.timestamp()), body)
    junk = f"v1a,{good[3:]} v1,not-base64! v1,a,b v2,{good[3:]} {good}"
    assert isinstance(
        verify([SECRET], headers(body, msg_id="m1", sig=junk), body, now=NOW), Verified
    )
    only_other_versions = f"v1a,{good[3:]} v2,{good[3:]}"
    hdrs = headers(body, msg_id="m1", sig=only_other_versions)
    assert verify([SECRET], hdrs, body, now=NOW) == "no matching v1 signature"


def test_receiver_side_rotation_accepts_old_and_new_secret():
    body = b"{}"
    assert isinstance(
        verify([SECRET, OLD_SECRET], headers(body, OLD_SECRET), body, now=NOW), Verified
    )
    assert isinstance(verify([SECRET], headers(body, OLD_SECRET), body, now=NOW), str)


@pytest.mark.parametrize(
    "hdrs, reason",
    [
        ({"webhook-id": "m", "webhook-timestamp": "1"}, "headers missing"),
        ({"webhook-id": "m", "webhook-timestamp": "1.5e9", "webhook-signature": "v1,x"}, "unix"),
        ({"webhook-id": "m", "webhook-timestamp": "-17", "webhook-signature": "v1,x"}, "unix"),
    ],
)
def test_missing_or_malformed_headers_are_reasons_not_exceptions(hdrs, reason):
    assert reason in verify([SECRET], hdrs, b"{}", now=NOW)


@pytest.mark.parametrize(
    "secret",
    [
        "MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw",  # no prefix
        "whsec_not base64!",
        "whsec_" + base64.b64encode(b"k" * 23).decode(),  # too short
        "whsec_" + base64.b64encode(b"k" * 65).decode(),  # too long
    ],
)
def test_unusable_secrets_raise_config_errors(secret):
    with pytest.raises(SigningConfigError):
        decode_secret(secret)


def test_has_signature_headers_is_case_insensitive():
    assert has_signature_headers({"Webhook-Signature": "v1,x"})
    assert not has_signature_headers({"content-type": "application/json"})


# --- intake --------------------------------------------------------------------------------


def test_signed_delivery_needs_no_path_token_and_keys_on_event_id():
    body = event()
    raw = json.dumps(body).encode()
    res = run(body, headers(raw), raw)
    assert res.outcome is IntakeOutcome.ACCEPTED
    assert res.event.event_key == "smartlead:event:evt_01example"


def test_without_event_id_the_verified_webhook_id_is_the_key_across_retries():
    body = event(event_id=None)
    raw = json.dumps(body).encode()
    seen = MemorySeenEvents()
    first = run(body, headers(raw, msg_id="msg_retry"), raw, seen=seen)
    assert first.event.event_key == "smartlead:msg:msg_retry"
    # the sender's retry: same webhook-id, new timestamp and signature
    retry = headers(raw, msg_id="msg_retry", ts=int(NOW.timestamp()) - 60)
    assert run(body, retry, raw, seen=seen).outcome is IntakeOutcome.DUPLICATE


def test_bad_signature_is_rejected_even_with_the_right_path_token():
    body = event()
    raw = json.dumps(body).encode()
    res = run(body, headers(raw, OLD_SECRET), raw, token=TOKEN)
    assert res.outcome is IntakeOutcome.REJECTED
    assert "signature rejected" in res.reason


def test_signed_headers_without_raw_body_are_rejected():
    body = event()
    raw = json.dumps(body).encode()
    res = intake(
        "smartlead", body, now=NOW, config=config(), seen=MemorySeenEvents(), headers=headers(raw)
    )
    assert res.outcome is IntakeOutcome.REJECTED
    assert "raw body" in res.reason


def test_unsigned_delivery_falls_back_to_the_path_token_unless_signed_only():
    body = event()
    assert run(body, {}, token=TOKEN).outcome is IntakeOutcome.ACCEPTED
    assert run(body, {}, token="guess").outcome is IntakeOutcome.REJECTED
    strict = config(signed_only=frozenset({"smartlead"}))
    res = run(body, {}, token=TOKEN, cfg=strict)
    assert res.outcome is IntakeOutcome.REJECTED
    assert "unsigned" in res.reason


def test_signature_headers_are_ignored_when_no_secret_is_configured():
    body = event()
    raw = json.dumps(body).encode()
    cfg = IntakeConfig(path_tokens={"smartlead": TOKEN})
    assert run(body, headers(raw), raw, token=TOKEN, cfg=cfg).outcome is IntakeOutcome.ACCEPTED
    assert run(body, headers(raw), raw, cfg=cfg).outcome is IntakeOutcome.REJECTED


def test_test_events_are_ignored_after_auth_and_never_recorded():
    seen = MemorySeenEvents()
    assert run(event(is_test=True), {}, token=TOKEN, seen=seen).outcome is IntakeOutcome.IGNORED
    assert run(event(is_test=True), {}, token="guess").outcome is IntakeOutcome.REJECTED
    assert run(event(), {}, token=TOKEN, seen=seen).outcome is IntakeOutcome.ACCEPTED


def test_create_webhook_enum_names_are_mapped():
    bounce = run(event(event_type="EMAIL_BOUNCE", event_id="b1"), {}, token=TOKEN)
    assert bounce.outcome is IntakeOutcome.ACCEPTED
    assert bounce.event.kind == "bounce"
    for name in ("EMAIL_ACCOUNT_DISCONNECTED", "LINKEDIN_DISCONNECTED"):
        res = run(event(event_type=name, event_id=name, to_email=None), {}, token=TOKEN)
        assert res.outcome is IntakeOutcome.ALERT
        assert "sender health" in res.reason
    untracked = run(event(event_type="UNTRACKED_REPLIES", event_id="u1"), {}, token=TOKEN)
    assert untracked.outcome is IntakeOutcome.ALERT
    assert "review by hand" in untracked.reason
    for name in (
        "FIRST_EMAIL_SENT",
        "MANUAL_REPLY_SENT",
        "MANUAL_STEP_REACHED",
        "CAMPAIGN_STATUS_CHANGED",
    ):
        assert run(event(event_type=name), {}, token=TOKEN).outcome is IntakeOutcome.IGNORED


# --- API -----------------------------------------------------------------------------------


def client(cfg=None):
    service = ReplyService(cfg or config(), MemorySeenEvents(), clock=lambda: NOW)
    return TestClient(create_app(service, api_token="api-token-0123456789"))


def test_api_verifies_the_raw_bytes_as_sent():
    # odd spacing on purpose: re-dumping the parsed JSON would change the bytes
    raw = json.dumps(event(), separators=(" ,", " : ")).encode()
    c = client()
    r = c.post("/v1/intake/smartlead", content=raw, headers=headers(raw))
    assert r.status_code == 200
    assert r.json()["outcome"] == "accepted"
    replay = c.post("/v1/intake/smartlead", content=raw, headers=headers(raw))
    assert replay.json()["outcome"] == "duplicate"


def test_api_answers_401_on_a_bad_signature_so_the_sender_retries():
    raw = json.dumps(event()).encode()
    tampered = raw.replace(b"remove me", b"call me!!")
    r = client().post("/v1/intake/smartlead", content=tampered, headers=headers(raw))
    assert r.status_code == 401
    assert r.json()["outcome"] == "rejected"


def test_app_from_env_reads_signing_secrets_and_checks_them_at_start():
    env = {
        "REPLYROUTING_API_TOKEN": "api-token-0123456789",
        "REPLYROUTING_SMARTLEAD_SIGNING_SECRETS": f"{SECRET} {OLD_SECRET}",
        "REPLYROUTING_SIGNED_ONLY": "smartlead",
    }
    app = app_from_env(env)  # real clock: sign with the current time, not the fixed NOW
    raw = json.dumps(event()).encode()
    fresh = int(datetime.now(UTC).timestamp())
    with TestClient(app) as c:
        old = c.post(
            "/v1/intake/smartlead", content=raw, headers=headers(raw, OLD_SECRET, ts=fresh)
        )
        assert old.status_code == 200
        unsigned = c.post("/v1/intake/smartlead", content=raw)
        assert unsigned.status_code == 401
    with pytest.raises(SigningConfigError):
        app_from_env({**env, "REPLYROUTING_SMARTLEAD_SIGNING_SECRETS": "whsec_short"})
    with pytest.raises(RuntimeError, match="without a signing secret"):
        app_from_env({"REPLYROUTING_API_TOKEN": "x", "REPLYROUTING_SIGNED_ONLY": "instantly"})
