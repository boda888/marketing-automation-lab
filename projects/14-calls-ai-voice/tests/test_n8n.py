"""n8n/queue-sync-tick.json checked against the service (structure only, no live n8n).

The IF nodes' rules are mirrored in `branch()` and fed real responses of the sync route
from a local fake Aircall, so each status the service can answer lands on the right node.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from aircall_server import FakeAircallServer
from calls import CallStore, EngagementEvent, Lead
from calls.aircall import AircallQueueClient
from calls.api import create_app
from calls.cli import SyncConfig
from calls.ticklock import TickLock
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
WF = json.loads((ROOT / "n8n" / "queue-sync-tick.json").read_text())
NODES = {n["name"]: n for n in WF["nodes"]}

TRIGGER = "Every 5 minutes"
SYNC = "Sync dialer queues (POST /v1/calls/queue/sync)"
RAN = "Tick ran?"
CLEAN = "Tick clean?"
ALERT = "Alert: queue sync needs a look"
PING = "Heartbeat ok (POST /v1/watchdog/checks/calls-queue-sync/ping)"
BUSY = "Skipped: tick still running?"
SKIP = "Skip: previous tick still running"
STOP = "Stop: queue sync refused"
TOKEN = "api-token-0123456789"


def targets(name, output=0):
    main = WF["connections"].get(name, {}).get("main", [])
    return [link["node"] for link in main[output]] if output < len(main) else []


def condition(name):
    (cond,) = NODES[name]["parameters"]["conditions"]["conditions"]
    return cond


def test_chain_and_branches():
    for a, b in [(TRIGGER, "Config"), ("Config", SYNC), (SYNC, RAN)]:
        assert targets(a) == [b]
    assert targets(RAN, 0) == [CLEAN] and targets(RAN, 1) == [BUSY]
    assert targets(CLEAN, 0) == [PING] and targets(CLEAN, 1) == [ALERT]
    assert targets(ALERT) == [PING]  # a tick that ran pings even when it needs a look
    assert targets(BUSY, 0) == [SKIP] and targets(BUSY, 1) == [STOP]
    assert targets(SKIP) == [] and targets(STOP) == [] and targets(PING) == []
    assert NODES[STOP]["type"] == "n8n-nodes-base.stopAndError"


def test_if_rules_read_status_and_ok():
    assert (condition(RAN)["leftValue"], condition(RAN)["rightValue"]) == (
        "={{ $json.statusCode }}",
        200,
    )
    assert (condition(BUSY)["leftValue"], condition(BUSY)["rightValue"]) == (
        "={{ $json.statusCode }}",
        409,
    )
    assert condition(CLEAN)["leftValue"] == "={{ $json.body.ok }}"
    assert condition(CLEAN)["operator"]["operation"] == "true"


def test_sync_call_is_authenticated_unretried_and_fits_the_period():
    node = NODES[SYNC]
    p = node["parameters"]
    assert p["url"].endswith("/v1/calls/queue/sync") and p["method"] == "POST"
    assert p["genericAuthType"] == "httpHeaderAuth"
    assert node["retryOnFail"] is False
    resp = p["options"]["response"]["response"]
    assert resp["fullResponse"] is True and resp["neverError"] is True
    (rule,) = NODES[TRIGGER]["parameters"]["rule"]["interval"]
    period_ms = rule["minutesInterval"] * 60_000
    # longer than the longest rate-limit wait the tick sleeps, shorter than the period
    fields = {f.name: f.default for f in dataclasses.fields(AircallQueueClient)}
    assert fields["max_wait_seconds"] * 1000 < p["options"]["timeout"] < period_ms
    assert "as_of" not in p["jsonBody"]  # the service's clock decides


def test_side_calls_never_fail_the_run_and_alert_carries_no_numbers():
    for name in (ALERT, PING):
        assert NODES[name]["onError"] == "continueRegularOutput"
    assert NODES[PING]["parameters"]["genericAuthType"] == "httpHeaderAuth"
    assert "calls-queue-sync/ping" in NODES[PING]["parameters"]["url"]
    body = NODES[ALERT]["parameters"]["jsonBody"]
    assert "counts" in body
    for field in ("add_failed", "foreign", "map_written", "needs_review"):
        assert field not in body
    assert WF["settings"]["errorWorkflow"]


def branch(response):
    """Mirror of the three IF nodes."""
    if response.status_code == 200:
        return PING if response.json()["ok"] is True else ALERT
    return SKIP if response.status_code == 409 else STOP


@pytest.fixture
def aircall():
    with FakeAircallServer() as srv:
        yield srv


def test_service_answers_land_on_the_right_nodes(tmp_path, aircall):
    db = str(tmp_path / "calls.db")
    store = CallStore(db)
    t0 = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
    with store.engine() as eng:
        lead = Lead("l1", "+442079460001", "rep-a")
        lead2 = Lead("l2", "+442079460002", "rep-b")
        for ld in (lead, lead2):
            lid = ld.lead_id
            ev = EngagementEvent("x", "r" + lid, lid, "reply", t0, reply_class="question")
            eng.ingest(ev, ld)
    cfg = SyncConfig(db, "Bearer o", {"rep-a": 101}, timeout=5, base_url=aircall.base_url)
    client = TestClient(create_app(store, api_token=TOKEN, sync=cfg))
    auth = {"Authorization": f"Bearer {TOKEN}"}

    # rep-b has no Aircall user: the tick runs but needs a look
    r = client.post("/v1/calls/queue/sync", headers=auth)
    assert branch(r) == ALERT and r.json()["counts"]["unread_queues"] == 1

    with TickLock(db):
        assert branch(client.post("/v1/calls/queue/sync", headers=auth)) == SKIP
    assert branch(client.post("/v1/calls/queue/sync")) == STOP  # wrong token

    clean = TestClient(create_app(store, api_token=TOKEN, sync=cfg))
    with store.engine() as eng:  # rep-b's lead stops: nothing left that needs a look
        eng.ingest(EngagementEvent("instantly", "u2", "l2", "unsubscribe", t0), lead2)
    assert branch(clean.post("/v1/calls/queue/sync", headers=auth)) == PING

    unconfigured = TestClient(create_app(store, api_token=TOKEN))
    assert branch(unconfigured.post("/v1/calls/queue/sync", headers=auth)) == STOP
