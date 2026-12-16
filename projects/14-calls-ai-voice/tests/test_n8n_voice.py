"""n8n/voice-dispatch-tick.json checked against the service (structure only, no live n8n).

The IF nodes' rules are mirrored in `branch()` and fed real answers of the dispatch route
(fake voice provider), so each status the service can give lands on the right node.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

from calls import CallStore, EngagementEvent, Lead
from calls.api import create_app
from calls.voice import FakeVoiceProvider, VoiceDispatcher
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
WF = json.loads((ROOT / "n8n" / "voice-dispatch-tick.json").read_text())
NODES = {n["name"]: n for n in WF["nodes"]}

TRIGGER = "Every 10 minutes"
DISPATCH = "Dispatch AI voice calls (POST /v1/calls/voice/dispatch)"
RAN = "Tick ran?"
CLEAN = "Tick clean?"
ALERT = "Alert: AI voice dispatch needs a look"
PING = "Heartbeat ok (POST /v1/watchdog/checks/calls-voice-dispatch/ping)"
STOP = "Stop: voice dispatch refused"
TOKEN = "api-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
T0 = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)


def targets(name, output=0):
    main = WF["connections"].get(name, {}).get("main", [])
    return [link["node"] for link in main[output]] if output < len(main) else []


def condition(name):
    (cond,) = NODES[name]["parameters"]["conditions"]["conditions"]
    return cond


def test_chain_and_branches():
    for a, b in [(TRIGGER, "Config"), ("Config", DISPATCH), (DISPATCH, RAN)]:
        assert targets(a) == [b]
    assert targets(RAN, 0) == [CLEAN] and targets(RAN, 1) == [STOP]
    assert targets(CLEAN, 0) == [PING] and targets(CLEAN, 1) == [ALERT]
    assert targets(ALERT) == [PING]
    assert targets(STOP) == [] and targets(PING) == []
    assert NODES[STOP]["type"] == "n8n-nodes-base.stopAndError"
    assert (condition(RAN)["leftValue"], condition(RAN)["rightValue"]) == (
        "={{ $json.statusCode }}",
        200,
    )
    assert condition(CLEAN)["leftValue"] == "={{ $json.body.ok }}"


def test_dispatch_call_is_authenticated_never_retried_and_fits_the_period():
    node = NODES[DISPATCH]
    p = node["parameters"]
    assert p["url"].endswith("/v1/calls/voice/dispatch") and p["method"] == "POST"
    assert p["genericAuthType"] == "httpHeaderAuth"
    assert node["retryOnFail"] is False  # a lost create is resolved by the ledger, not n8n
    resp = p["options"]["response"]["response"]
    assert resp["fullResponse"] is True and resp["neverError"] is True
    (rule,) = NODES[TRIGGER]["parameters"]["rule"]["interval"]
    assert p["options"]["timeout"] < rule["minutesInterval"] * 60_000
    assert "as_of" not in p["jsonBody"]  # the service's clock decides
    config = {a["name"]: a["value"] for a in NODES["Config"]["parameters"]["assignments"][
        "assignments"
    ]}  # fmt: skip
    assert 1 <= config["limit"] <= 500


def test_side_calls_never_fail_the_run_and_alert_carries_no_lead_data():
    for name in (ALERT, PING):
        assert NODES[name]["onError"] == "continueRegularOutput"
    assert "calls-voice-dispatch/ping" in NODES[PING]["parameters"]["url"]
    body = NODES[ALERT]["parameters"]["jsonBody"]
    assert "counts" in body and "outcome_unknown.count" in body
    for field in ("body.decisions", "outcome_unknown.attempts", "lead_id", "body.stopped }"):
        assert field not in body
    assert WF["settings"]["errorWorkflow"]


def branch(response):
    """Mirror of the two IF nodes."""
    if response.status_code == 200:
        return PING if response.json()["ok"] is True else ALERT
    return STOP


def test_service_answers_land_on_the_right_nodes(tmp_path):
    store = CallStore(str(tmp_path / "calls.db"))
    with store.engine() as eng:
        for lid, phone in (("l1", "+442079460001"), ("l2", "+442079460002")):
            ev = EngagementEvent("x", "r" + lid, lid, "reply", T0, reply_class="question")
            eng.ingest(ev, Lead(lid, phone, "ai-voice"))
    provider = FakeVoiceProvider(native_idempotency=False, script=["ok", "unknown_sent"])
    voice = VoiceDispatcher(provider, "agent-1")
    client = TestClient(create_app(store, TOKEN, voice=voice, voice_rep="ai-voice"))
    body = {"as_of": T0.isoformat()}

    first = client.post("/v1/calls/voice/dispatch", json=body, headers=AUTH)
    assert branch(first) == ALERT  # l2's create timed out: outcome_unknown
    assert branch(client.post("/v1/calls/voice/dispatch", json=body)) == STOP  # no token
    unconfigured = TestClient(create_app(store, TOKEN))
    assert branch(unconfigured.post("/v1/calls/voice/dispatch", headers=AUTH)) == STOP

    clean_store = CallStore(str(tmp_path / "clean.db"))
    with clean_store.engine() as eng:
        ev = EngagementEvent("x", "r1", "l1", "reply", T0, reply_class="question")
        eng.ingest(ev, Lead("l1", "+442079460001", "ai-voice"))
    clean = TestClient(
        create_app(
            clean_store,
            TOKEN,
            voice=VoiceDispatcher(FakeVoiceProvider(), "agent-1"),
            voice_rep="ai-voice",
        )
    )
    assert branch(clean.post("/v1/calls/voice/dispatch", json=body, headers=AUTH)) == PING


def test_alert_points_a_person_at_the_review_and_resolve_routes(tmp_path):
    """The alert's `review` / `resolve` paths are real routes: following them with the
    bearer token lists the unknown attempt and resolves it, so nobody needs SQL."""
    body = NODES[ALERT]["parameters"]["jsonBody"]
    review = re.search(r"'(/v1/calls/voice/attempts\?state=outcome_unknown)'", body).group(1)
    resolve = re.search(r"'(/v1/calls/voice/attempts/\{idempotency_key\}/resolve)'", body)
    assert "calls_url" in body and "outcome_unknown.count > 0 ?" in body  # null when none
    store = CallStore(str(tmp_path / "calls.db"))
    with store.engine() as eng:
        ev = EngagementEvent("x", "r1", "l1", "reply", T0, reply_class="question")
        eng.ingest(ev, Lead("l1", "+442079460001", "ai-voice"))
    provider = FakeVoiceProvider(native_idempotency=False, script=["unknown_sent"])
    client = TestClient(
        create_app(store, TOKEN, voice=VoiceDispatcher(provider, "agent-1"), voice_rep="ai-voice")
    )
    tick = client.post("/v1/calls/voice/dispatch", json={"as_of": T0.isoformat()}, headers=AUTH)
    assert tick.json()["outcome_unknown"]["count"] == 1
    assert client.get(review).status_code == 401  # the link alone opens nothing
    (listed,) = client.get(review, headers=AUTH).json()["attempts"]
    path = resolve.group(1).replace("{idempotency_key}", listed["idempotency_key"])
    answer = {"resolution": "adopt", "call_id": "9001", "note": "ops: call found in Aircall"}
    done = client.post(path, json=answer, headers=AUTH)
    assert done.status_code == 200 and done.json()["state"] == "queued"
    assert client.get(review, headers=AUTH).json()["attempts"] == []
