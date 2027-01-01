"""n8n/aircall-webhook-health.json checked against the service (structure only, no live n8n).

The IF rules are mirrored in `branch()` and fed real answers of the check route from an
in-memory fake Aircall, so each answer the service can give lands on the right node.
"""

from __future__ import annotations

import json
from pathlib import Path

from calls import CallStore
from calls.api import create_app
from calls.cli import SyncConfig
from fastapi.testclient import TestClient
from test_aircall_webhooks import EXPECTED, SECRET, FakeHooks, hook

ROOT = Path(__file__).resolve().parents[1]
WF = json.loads((ROOT / "n8n" / "aircall-webhook-health.json").read_text())
NODES = {n["name"]: n for n in WF["nodes"]}

TRIGGER = "Every 6 hours"
CHECK = "Check Aircall webhooks (POST /v1/calls/aircall/webhooks/check)"
RAN = "Check ran?"
OK = "Intake hook healthy?"
ALERT = "Alert: Aircall webhook needs a look"
PING = "Heartbeat ok (POST /v1/watchdog/checks/calls-aircall-webhooks/ping)"
STOP = "Stop: webhook check refused"
TOKEN = "api-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def targets(name, output=0):
    main = WF["connections"].get(name, {}).get("main", [])
    return [link["node"] for link in main[output]] if output < len(main) else []


def condition(name):
    (cond,) = NODES[name]["parameters"]["conditions"]["conditions"]
    return cond


def config():
    rows = NODES["Config"]["parameters"]["assignments"]["assignments"]
    return {a["name"]: a["value"] for a in rows}


def branch(status_code, body):
    """The two IF nodes: 200 -> healthy? (body.ok true) -> ping, else alert -> ping."""
    assert condition(RAN)["leftValue"] == "={{ $json.statusCode }}"
    if status_code != condition(RAN)["rightValue"]:
        return targets(RAN, 1)
    assert condition(OK)["leftValue"] == "={{ $json.body.ok }}"
    return targets(OK, 0) if body.get("ok") is True else targets(OK, 1)


def test_chain_and_branches():
    for a, b in [(TRIGGER, "Config"), ("Config", CHECK), (CHECK, RAN)]:
        assert targets(a) == [b]
    assert targets(RAN, 0) == [OK] and targets(RAN, 1) == [STOP]
    assert targets(OK, 0) == [PING] and targets(OK, 1) == [ALERT]
    assert targets(ALERT) == [PING]  # a check that ran pings even when it alerts
    assert targets(PING) == [] and targets(STOP) == []
    assert NODES[STOP]["type"] == "n8n-nodes-base.stopAndError"
    assert WF["settings"]["errorWorkflow"]


def test_schedule_fits_aircalls_self_heal_window():
    (rule,) = NODES[TRIGGER]["parameters"]["rule"]["interval"]
    assert rule == {"field": "hours", "hoursInterval": 6}  # < 12 h self-heal window
    assert "period_seconds: 21600" in NODES[PING]["notes"]


def test_check_call_is_authenticated_unretried_and_report_only_by_default():
    node = NODES[CHECK]
    p = node["parameters"]
    assert p["url"].endswith("/v1/calls/aircall/webhooks/check") and p["method"] == "POST"
    assert p["genericAuthType"] == "httpHeaderAuth" and node["retryOnFail"] is False
    resp = p["options"]["response"]["response"]
    assert resp["fullResponse"] is True and resp["neverError"] is True
    assert config()["apply_reenable"] is False
    assert "apply_reenable === true" in p["jsonBody"]  # only a real boolean turns apply on


def test_alert_carries_kinds_and_ids_not_the_whole_body():
    body = NODES[ALERT]["parameters"]["jsonBody"]
    assert "f.kind" in body and "f.webhook_id" in body and "other_disabled" in body
    assert "token" not in body and "JSON.stringify($json.body)" not in body
    assert NODES[ALERT]["onError"] == "continueRegularOutput"


def make(tmp_path, fake, expected=EXPECTED):
    db = str(tmp_path / "calls.db")
    cfg = SyncConfig(db_path=db, authorization="Basic secret-pair", user_ids={"rep-a": 101})
    app = create_app(
        CallStore(db), api_token=TOKEN, sync=cfg, sync_transport=fake, webhook_expected=expected
    )
    return TestClient(app)


def post(api, apply=False):
    r = api.post("/v1/calls/aircall/webhooks/check", json={"apply": apply}, headers=AUTH)
    return r.status_code, r.json()


def test_real_answers_land_on_the_right_node(tmp_path):
    assert branch(*post(make(tmp_path, FakeHooks(hook("w1"))))) == [PING]
    disabled = FakeHooks(hook("w1", active=False))
    status, body = post(make(tmp_path, disabled))
    assert branch(status, body) == [ALERT] and SECRET not in json.dumps(body)
    status, body = post(make(tmp_path, disabled), apply=True)
    assert body["findings"][0]["kind"] == "reenabled" and branch(status, body) == [ALERT]
    assert branch(*post(make(tmp_path, disabled))) == [PING]  # next check: healthy again
    assert branch(*post(make(tmp_path, FakeHooks()))) == [ALERT]  # missing
    api = make(tmp_path, FakeHooks(), expected=None)
    assert branch(*post(api)) == [STOP]  # 503 not configured
    r = make(tmp_path, FakeHooks()).post("/v1/calls/aircall/webhooks/check")
    assert branch(r.status_code, r.json()) == [STOP]  # 401
