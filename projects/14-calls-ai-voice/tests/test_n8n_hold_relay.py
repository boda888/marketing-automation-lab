"""n8n/hold-relay-tick.json checked against the service (structure only, no live n8n).

The IF / Switch rules, the result body expression and the Code node's count are mirrored
in plain Python and fed real answers of the hold routes, so each vendor answer the relay
can get (2xx, 429, 5xx, 4xx, no answer, an unknown vendor) ends in the right outbox state
and on the right node. No sequencer is called.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from calls import CallStore
from calls.api import create_app
from calls.hold import VENDORS, HoldPlanner
from calls.store import DEFAULT_CLAIM, DEFAULT_MAX_HOLD_ATTEMPTS
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
WF = json.loads((ROOT / "n8n" / "hold-relay-tick.json").read_text())
NODES = {n["name"]: n for n in WF["nodes"]}

TRIGGER = "Every 5 minutes"
EXPIRE = "Expire lapsed holds (POST /v1/calls/holds/expire)"
EXPIRED = "Expire ran?"
CLAIM = "Claim requests (POST /v1/calls/holds/outbox/claim)"
CLAIMED = "Claim ran?"
ANY = "Anything to send?"
SPLIT = "One item per request"
ROUTE = "Route by vendor"
SEND = {v: f"Send to {v.capitalize()}" for v in VENDORS}
RESULT = "Post result (POST /v1/calls/holds/outbox/{id}/result)"
COUNT = "Count results"
CLEAN = "Relay clean?"
ALERT = "Alert: hold relay needs a look"
PING = "Heartbeat ok (POST /v1/watchdog/checks/calls-hold-relay/ping)"
STOP = "Stop: hold relay refused"
TOKEN = "api-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
# The expire route runs on the service's wall clock, so events are dated now: a fixed past
# date would have every lease already lapsed (and resumes queued) by the time tests run.
T0 = datetime.now(UTC).replace(microsecond=0)


def targets(name, output=0):
    main = WF["connections"].get(name, {}).get("main", [])
    return [link["node"] for link in main[output]] if output < len(main) else []


def condition(name):
    (cond,) = NODES[name]["parameters"]["conditions"]["conditions"]
    return cond


def config():
    assigns = NODES["Config"]["parameters"]["assignments"]["assignments"]
    return {a["name"]: a["value"] for a in assigns}


def test_chain_and_branches():
    chain = [(TRIGGER, "Config"), ("Config", EXPIRE), (EXPIRE, EXPIRED), (CLAIM, CLAIMED)]
    for a, b in chain + [(SPLIT, ROUTE), (RESULT, COUNT), (COUNT, CLEAN), (ALERT, PING)]:
        assert targets(a) == [b]
    assert targets(EXPIRED, 0) == [CLAIM] and targets(EXPIRED, 1) == [STOP]
    assert targets(CLAIMED, 0) == [ANY] and targets(CLAIMED, 1) == [STOP]
    assert targets(ANY, 0) == [SPLIT] and targets(ANY, 1) == [PING]  # nothing due still pings
    for i, vendor in enumerate(VENDORS):
        assert targets(ROUTE, i) == [SEND[vendor]] and targets(SEND[vendor]) == [RESULT]
    assert targets(ROUTE, len(VENDORS)) == [RESULT]  # no branch -> reported, never dropped
    assert targets(CLEAN, 0) == [PING] and targets(CLEAN, 1) == [ALERT]
    assert targets(STOP) == [] and targets(PING) == []
    assert NODES[STOP]["type"] == "n8n-nodes-base.stopAndError"
    assert NODES[PING]["executeOnce"] is True
    assert WF["settings"]["errorWorkflow"]


def test_switch_routes_each_vendor_the_service_can_queue():
    p = NODES[ROUTE]["parameters"]
    assert p["options"]["fallbackOutput"] == "extra"
    rules = [r["conditions"]["conditions"][0] for r in p["rules"]["values"]]
    assert [(r["leftValue"], r["rightValue"]) for r in rules] == [
        ("={{ $json.vendor }}", v) for v in VENDORS
    ]
    assert NODES[SPLIT]["parameters"]["fieldToSplitOut"] == "body.items"


def test_service_calls_are_authenticated_and_unretried():
    for name in (EXPIRE, CLAIM, RESULT, PING):
        node = NODES[name]
        assert node["parameters"]["genericAuthType"] == "httpHeaderAuth"
        assert node["retryOnFail"] is False
    for name in (EXPIRE, CLAIM):
        assert "as_of" not in NODES[name]["parameters"]["jsonBody"]  # the service's clock
    assert (
        "outbox/{{ $('One item per request').item.json.id }}/result"
        in (NODES[RESULT]["parameters"]["url"])
    )
    assert "calls-hold-relay/ping" in NODES[PING]["parameters"]["url"]


def test_vendor_calls_use_credentials_and_never_fail_the_run():
    auth = {"smartlead": "httpQueryAuth", "lemlist": "httpBasicAuth", "instantly": "httpBearerAuth"}
    for vendor, name in SEND.items():
        node = NODES[name]
        p = node["parameters"]
        assert p["authentication"] == "genericCredentialType"
        assert p["genericAuthType"] == auth[vendor]
        assert p["method"] == "={{ $json.request.method }}"
        expected = "={{ $('Config').first().json." + vendor + "_url + $json.request.path }}"
        assert p["url"] == expected
        assert "request.query" in p["jsonQuery"] and "request.body ?? {}" in p["jsonBody"]
        assert node["retryOnFail"] is False and node["onError"] == "continueRegularOutput"
        resp = p["options"]["response"]["response"]
        assert resp["fullResponse"] is True and resp["neverError"] is True
    for vendor in VENDORS:
        assert config()[f"{vendor}_url"].startswith("https://")


def test_a_tick_finishes_inside_the_claim_lease():
    """Every request of a tick is sent and answered before its claim lapses, so the next
    tick cannot claim it again while this one still holds it."""
    per_item = NODES[SEND["smartlead"]]["parameters"]["options"]["timeout"]
    assert all(NODES[n]["parameters"]["options"]["timeout"] == per_item for n in SEND.values())
    per_item += NODES[RESULT]["parameters"]["options"]["timeout"]
    assert config()["limit"] * per_item < DEFAULT_CLAIM.total_seconds() * 1000
    (rule,) = NODES[TRIGGER]["parameters"]["rule"]["interval"]
    assert rule["minutesInterval"] * 60 > DEFAULT_CLAIM.total_seconds()


def test_alert_carries_counts_only():
    body = NODES[ALERT]["parameters"]["jsonBody"]
    assert "$json.counts" in body and "state=failed" in body
    for field in ("lead_id", "campaign_id", "request", "last_error"):
        assert field not in body
    for name in (ALERT, PING):
        assert NODES[name]["onError"] == "continueRegularOutput"
    # the error text sent back is the status code only: a vendor body can echo an e-mail
    assert "$json.body" not in NODES[RESULT]["parameters"]["jsonBody"]


# -- mirrors of the expressions -------------------------------------------------------


def route(item):
    return SEND.get(item["vendor"], RESULT)


def result_body(answer):
    """Mirror of the Post result node's jsonBody: `answer` is what reached that node."""
    if "request" in answer:  # the outbox item itself: the Switch fallback
        return {"result": "failed", "error": "no relay branch for vendor " + answer["vendor"]}
    status = answer.get("statusCode")
    error = f"HTTP {status}" if status else "no answer (timeout or connection error)"
    return {"status_code": status, "error": error}


def count(responses):
    """Mirror of the Count results Code node."""
    counts = {"sent": 0, "retry": 0, "failed": 0, "unreported": 0}
    for r in responses:
        state = r.json()["state"] if r is not None and r.status_code == 200 else None
        key = {"sent": "sent", "pending": "retry", "failed": "failed"}.get(state, "unreported")
        counts[key] += 1
    return {"counts": counts, "ok": counts["failed"] == 0 and counts["unreported"] == 0}


def test_mirrors_match_the_node_expressions():
    body = NODES[RESULT]["parameters"]["jsonBody"]
    for part in ("$json.request !== undefined", "result: 'failed'", "$json.statusCode ?? null",
                 "'HTTP ' + $json.statusCode", "no relay branch for vendor"):  # fmt: skip
        assert part in body
    js = NODES[COUNT]["parameters"]["jsCode"]
    assert "item.json.statusCode === 200 ? item.json.body.state : null" in js
    assert "counts.failed === 0 && counts.unreported === 0" in js
    assert condition(CLEAN)["leftValue"] == "={{ $json.ok }}"
    assert (condition(ANY)["leftValue"], condition(ANY)["rightValue"]) == (
        "={{ $json.body.count }}",
        0,
    )
    for name in (EXPIRED, CLAIMED):
        assert (condition(name)["leftValue"], condition(name)["rightValue"]) == (
            "={{ $json.statusCode }}",
            200,
        )


@pytest.fixture
def store(tmp_path):
    with CallStore(tmp_path / "calls.db") as s:
        yield s


@pytest.fixture
def client(store):
    planner = HoldPlanner(lease=timedelta(days=2))
    return TestClient(create_app(store, api_token=TOKEN, hold_planner=planner))


def open_hold(client, n, vendor="smartlead"):
    event = {"source": "smartlead", "event_id": f"r{n}", "lead_id": f"lead-{n}", "kind": "reply",
             "at": T0.isoformat(), "reply_class": "interested"}  # fmt: skip
    lead = {"lead_id": f"lead-{n}", "phone": f"+44 20 7946 000{n}", "owner_rep": "rep-a"}
    seq = {"vendor": vendor, "campaign_id": "101", "lead_id": f"50{n}"}
    r = client.post(
        "/v1/calls/events", json={"items": [{"event": event, "lead": lead, "sequence": seq}]},
        headers=AUTH,
    )  # fmt: skip
    assert r.status_code == 200 and r.json()["decisions"][0]["hold"]["action"] == "pause"


def tick(client, answers):
    """One run of the workflow with `answers[vendor lead id]` as the vendor's reply."""
    expired = client.post("/v1/calls/holds/expire", json={}, headers=AUTH)
    if expired.status_code != 200:
        return STOP, None
    claimed = client.post(
        "/v1/calls/holds/outbox/claim", json={"limit": config()["limit"]}, headers=AUTH
    )
    if claimed.status_code != 200:
        return STOP, None
    if not claimed.json()["count"] > 0:
        return PING, None
    responses = []
    for item in claimed.json()["items"]:
        if route(item) == RESULT:
            answer = item
        else:
            assert item["request"]["method"] in ("POST", "PATCH")
            answer = answers[item["lead_id"]]
        url = f"/v1/calls/holds/outbox/{item['id']}/result"
        responses.append(client.post(url, json=result_body(answer), headers=AUTH))
    summary = count(responses)
    return (PING if summary["ok"] else ALERT), summary["counts"]


def test_vendor_answers_end_in_the_right_state_and_node(client, store):
    for n in (1, 2, 3, 4):
        open_hold(client, n)
    answers = {"501": {"statusCode": 200}, "502": {"statusCode": 429},
               "503": {"error": "timeout"}, "504": {"statusCode": 503}}  # fmt: skip
    node, counts = tick(client, answers)
    assert (node, counts) == (PING, {"sent": 1, "retry": 3, "failed": 0, "unreported": 0})

    answers["502"] = {"statusCode": 404}  # lead not in campaign: a refusal for review
    node, counts = tick(client, answers)
    assert (node, counts) == (ALERT, {"sent": 0, "retry": 2, "failed": 1, "unreported": 0})
    [failed] = store.hold_outbox("failed")
    assert (failed.ref.lead_id, failed.last_error) == ("502", "HTTP 404")


def test_unknown_answers_give_up_after_max_attempts(client, store):
    open_hold(client, 1)
    lost = {"501": {"error": "ETIMEDOUT"}}
    nodes = [tick(client, lost)[0] for _ in range(DEFAULT_MAX_HOLD_ATTEMPTS)]
    assert nodes == [PING] * (DEFAULT_MAX_HOLD_ATTEMPTS - 1) + [ALERT]
    assert store.hold_outbox("failed")[0].last_error.startswith("no answer")
    assert tick(client, lost)[0] == PING  # nothing left to send


def test_an_item_without_a_vendor_branch_is_failed_not_dropped(client, store):
    open_hold(client, 1)
    [item] = client.post("/v1/calls/holds/outbox/claim", headers=AUTH).json()["items"]
    stray = {**item, "vendor": "other"}  # what the fallback output would carry
    assert route(stray) == RESULT
    r = client.post(
        f"/v1/calls/holds/outbox/{item['id']}/result", json=result_body(stray), headers=AUTH
    )
    assert r.json()["state"] == "failed" and count([r])["ok"] is False


def test_refused_service_calls_stop_the_run(store):
    off = TestClient(create_app(store, api_token=TOKEN))  # holds off -> 503
    assert tick(off, {})[0] == STOP
    planner = HoldPlanner()
    wrong = TestClient(create_app(store, api_token="another-token-0000", hold_planner=planner))
    assert tick(wrong, {})[0] == STOP
