"""n8n/hold-reconcile-smartlead.json checked against the service (structure only, no live n8n).

The pagination stop rule, the three Code nodes and the IF rules are mirrored in plain
Python and fed a fake Smartlead's pages and the reconcile routes' real answers, so a full
read, a failed page, a read the service refuses and a missing pause each end on the right
node with the right counts. No Smartlead API is called.
"""

from __future__ import annotations

import json
import math
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from calls import CallStore
from calls.api import create_app
from calls.hold import Hold, HoldPlanner, SequenceRef
from calls.smartlead_paused import PAGE_LIMIT
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
WF = json.loads((ROOT / "n8n" / "hold-reconcile-smartlead.json").read_text())
NODES = {n["name"]: n for n in WF["nodes"]}

TRIGGER = "Every 6 hours"
LIST = "List campaigns (GET /v1/calls/holds/reconcile/smartlead/campaigns)"
LISTED = "Listed?"
ANY = "Any campaign?"
SPLIT = "One item per campaign"
LOOP = "Loop over campaigns"
READ = "Read paused pages (Smartlead GET /campaigns/{id}/leads?status=PAUSED)"
COLLECT = "Collect pages"
COMPLETE = "Read complete?"
RECON = "Reconcile (POST /v1/calls/holds/reconcile/smartlead)"
RESULT = "Campaign result"
SUMMARY = "Summarize"
CLEAN = "Reconcile clean?"
ALERT = "Alert: hold reconcile needs a look"
PING = "Heartbeat ok (POST /v1/watchdog/checks/calls-hold-reconcile/ping)"
STOP = "Stop: hold reconcile refused"
TOKEN = "api-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
# The routes run on the service's wall clock, so holds are dated around now.
NOW = datetime.now(UTC).replace(microsecond=0)


def targets(name, output=0):
    main = WF["connections"].get(name, {}).get("main", [])
    return [link["node"] for link in main[output]] if output < len(main) else []


def config():
    assigns = NODES["Config"]["parameters"]["assignments"]["assignments"]
    return {a["name"]: a["value"] for a in assigns}


def pagination():
    return NODES[READ]["parameters"]["options"]["pagination"]["pagination"]


def test_chain_and_branches():
    for a, b in [(TRIGGER, "Config"), ("Config", LIST), (LIST, LISTED), (SPLIT, LOOP),
                 (READ, COLLECT), (COLLECT, COMPLETE), (RECON, RESULT), (RESULT, LOOP),
                 (SUMMARY, CLEAN), (ALERT, PING)]:  # fmt: skip
        assert targets(a) == [b]
    assert targets(LISTED, 0) == [ANY] and targets(LISTED, 1) == [STOP]
    assert targets(ANY, 0) == [SPLIT] and targets(ANY, 1) == [PING]  # nothing to read pings
    assert targets(LOOP, 0) == [SUMMARY] and targets(LOOP, 1) == [READ]  # done, loop
    assert targets(COMPLETE, 0) == [RECON] and targets(COMPLETE, 1) == [RESULT]
    assert targets(CLEAN, 0) == [PING] and targets(CLEAN, 1) == [ALERT]
    assert targets(STOP) == [] and targets(PING) == []
    assert NODES[LOOP]["type"] == "n8n-nodes-base.splitInBatches"
    assert NODES[LOOP]["typeVersion"] == 3 and NODES[LOOP]["parameters"]["batchSize"] == 1
    assert NODES[STOP]["type"] == "n8n-nodes-base.stopAndError"
    assert NODES[PING]["executeOnce"] is True
    assert WF["settings"]["errorWorkflow"]
    assert config()["apply"] is False  # report only until the owner turns it on


def test_service_calls_are_authenticated_and_unretried():
    for name in (LIST, RECON, PING):
        node = NODES[name]
        assert node["parameters"]["genericAuthType"] == "httpHeaderAuth"
        assert node["retryOnFail"] is False
    assert "as_of" not in NODES[RECON]["parameters"]["jsonBody"]  # the service's clock
    assert "apply: $('Config').first().json.apply" in NODES[RECON]["parameters"]["jsonBody"]
    assert "ended_within_days" in NODES[LIST]["parameters"]["jsonQuery"]
    assert "calls-hold-reconcile/ping" in NODES[PING]["parameters"]["url"]
    assert NODES[SPLIT]["parameters"]["fieldToSplitOut"] == "body.campaigns"


def test_smartlead_read_pages_by_offset_with_a_credential():
    node = NODES[READ]
    p = node["parameters"]
    assert p["authentication"] == "genericCredentialType"
    assert p["genericAuthType"] == "httpQueryAuth"  # api_key in the query, never inline
    assert p["url"] == "={{ $('Config').first().json.smartlead_url + $json.request.path }}"
    assert "$json.request.query" in p["jsonQuery"]
    assert node["retryOnFail"] is False and node["onError"] == "continueRegularOutput"
    resp = p["options"]["response"]["response"]
    assert resp["fullResponse"] is True and resp["neverError"] is True
    pg = pagination()
    assert pg["paginationMode"] == "updateAParameterInEachRequest"
    [param] = pg["parameters"]["parameters"]
    assert (param["type"], param["name"]) == ("qs", "offset")
    # $pageCount is 0 on the first request: offsets 0, 100, 200 ... match Collect pages
    assert param["value"] == f"={{{{ $pageCount * {PAGE_LIMIT} }}}}"
    assert pg["paginationCompleteWhen"] == "other" and pg["limitPagesFetched"] is True
    assert pg["maxRequests"] * PAGE_LIMIT <= 500 * PAGE_LIMIT  # route takes <= 500 pages
    assert f"i * {PAGE_LIMIT}" in NODES[COLLECT]["parameters"]["jsCode"]
    assert config()["smartlead_url"].startswith("https://")


# -- mirrors of the expressions and Code nodes ----------------------------------------


def complete(response, page_count):
    """Mirror of the pagination completeExpression (`page_count` = pages fetched so far)."""
    body = response.get("body")
    rows = body if isinstance(body, list) else (body or {}).get("data")
    if response["statusCode"] != 200 or not isinstance(rows, list):
        return True
    total = (body or {}).get("total_leads") if isinstance(body, dict) else None
    return len(rows) < PAGE_LIMIT or page_count * PAGE_LIMIT >= (
        math.inf if total is None else int(total)
    )


def collect(campaign_id, responses):
    """Mirror of the Collect pages Code node."""
    pages, error = [], None
    for i, r in enumerate(responses):
        if r.get("statusCode") != 200:
            error = f"HTTP {r['statusCode']}" if r.get("statusCode") else "no answer"
            break
        pages.append({"offset": i * PAGE_LIMIT, "body": r["body"]})
    if error is None and not pages:
        error = "no pages"
    return {"campaign_id": campaign_id, "read_ok": error is None, "error": error, "pages": pages}


def campaign_result(campaign_id, item):
    """Mirror of the Campaign result Code node."""
    if "pages" in item:
        return {"campaign_id": campaign_id, "state": "read_failed", "error": item["error"]}
    if item.get("statusCode") == 200:
        b = item["body"]
        counts = {k: len(b[k]) for k in ("resume", "queued", "in_flight", "missing", "foreign")}
        return {"campaign_id": campaign_id, "state": "ok", **counts}
    state = "incomplete" if item.get("statusCode") == 422 else "refused"
    return {"campaign_id": campaign_id, "state": state}


def summarize(results, applied):
    """Mirror of the Summarize Code node."""
    counts = dict.fromkeys(
        ("campaigns", "ok", "read_failed", "incomplete", "refused",
         "resume", "queued", "in_flight", "missing", "foreign"), 0,
    )  # fmt: skip
    problems = []
    for r in results:
        counts["campaigns"] += 1
        counts[r["state"]] += 1
        for k in ("resume", "queued", "in_flight", "missing", "foreign"):
            counts[k] += r.get(k, 0)
        if r["state"] != "ok" or r.get("missing", 0) > 0 or (not applied and r.get("resume", 0)):
            problems.append(r["campaign_id"])
    return {"applied": applied, "counts": counts, "problems": problems, "ok": not problems}


def test_mirrors_match_the_node_code():
    expr = pagination()["completeExpression"]
    for part in ("$response.statusCode !== 200", f".length < {PAGE_LIMIT}",
                 f"$pageCount * {PAGE_LIMIT} >= Number(", "total_leads ?? Infinity"):  # fmt: skip
        assert part in expr
    js = NODES[COLLECT]["parameters"]["jsCode"]
    assert "if (j.statusCode !== 200)" in js and "error = 'no pages'" in js
    assert "$('Loop over campaigns').first().json" in js
    js = NODES[RESULT]["parameters"]["jsCode"]
    assert "j.pages !== undefined" in js and "j.statusCode === 422 ? 'incomplete'" in js
    js = NODES[SUMMARY]["parameters"]["jsCode"]
    assert "r.state !== 'ok' || r.missing > 0 || (!applied && r.resume > 0)" in js
    for k in ("resume", "queued", "in_flight", "missing", "foreign"):
        assert f"'{k}'" in js


@pytest.mark.parametrize(
    ("response", "pages_so_far", "done"),
    [
        ({"statusCode": 200, "body": {"data": [{}] * 100, "total_leads": 250}}, 1, False),
        ({"statusCode": 200, "body": {"data": [{}] * 50, "total_leads": 250}}, 3, True),
        ({"statusCode": 200, "body": {"data": [{}] * 100, "total_leads": 200}}, 2, True),
        ({"statusCode": 200, "body": {"data": [{}] * 100}}, 1, False),
        ({"statusCode": 200, "body": [{}] * 3}, 1, True),
        ({"statusCode": 429, "body": {}}, 1, True),  # stop, never page past a refusal
        ({"statusCode": 200, "body": {}}, 1, True),
    ],
)
def test_pagination_stops_on_a_short_page_the_total_or_a_refusal(response, pages_so_far, done):
    assert complete(response, pages_so_far) is done


# -- one pass against the service -------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    with CallStore(tmp_path / "calls.db") as s:
        yield s


def client_for(store):
    planner = HoldPlanner(lease=timedelta(days=2))
    return TestClient(create_app(store, api_token=TOKEN, hold_planner=planner))


def seed(store, *holds):
    with store.holds() as book:
        for h in holds:
            book.holds[h.ref] = h


def hold(campaign, lead, state="held"):
    ref = SequenceRef("smartlead", campaign, str(lead))
    ended = NOW - timedelta(hours=2) if state != "held" else None
    return Hold("t-1", ref, NOW - timedelta(hours=3), NOW + timedelta(days=2), state, ended)


def smartlead(paused, fail_at=None):
    """A fake Smartlead: `paused[campaign]` = lead ids, served as the pagination asks."""

    def get(path, query):
        campaign = path.split("/")[2]
        offset = int(query["offset"])
        if fail_at == (campaign, offset):
            return {"statusCode": 429, "body": {"message": "rate limited"}}
        ids = paused.get(campaign, [])
        rows = [{"status": "PAUSED", "lead": {"id": i, "email": f"l{i}@acme.example"}}
                for i in ids[offset : offset + int(query["limit"])]]  # fmt: skip
        return {"statusCode": 200, "body": {"total_leads": len(ids), "data": rows}}

    return get


def run_pass(client, vendor, applied=False):
    """One run of the workflow; returns (last node, summary or None, page requests made)."""
    listed = client.get(
        "/v1/calls/holds/reconcile/smartlead/campaigns",
        params={"ended_within_days": config()["ended_within_days"]},
        headers=AUTH,
    )
    if listed.status_code != 200:
        return STOP, None, []
    body = listed.json()
    if not body["count"] > 0:
        return PING, None, []
    results, requests = [], []
    for campaign in body["campaigns"]:  # the loop, one campaign at a time
        responses, page_count = [], 0
        while True:
            query = {**campaign["request"]["query"], "offset": str(page_count * PAGE_LIMIT)}
            requests.append((campaign["campaign_id"], query["offset"]))
            r = vendor(campaign["request"]["path"], query)
            responses.append(r)
            page_count += 1
            if page_count >= pagination()["maxRequests"] or complete(r, page_count):
                break
        item = collect(campaign["campaign_id"], responses)
        if item["read_ok"]:
            answer = client.post(
                "/v1/calls/holds/reconcile/smartlead",
                json={"campaign_id": item["campaign_id"], "pages": item["pages"],
                      "apply": applied},
                headers=AUTH,
            )  # fmt: skip
            item = {"statusCode": answer.status_code, "body": answer.json()}
        results.append(campaign_result(campaign["campaign_id"], item))
    summary = summarize(results, applied)
    return (PING if summary["ok"] else ALERT), summary, requests


def test_a_clean_pass_reads_every_page_and_pings(store):
    client = client_for(store)
    ids = list(range(1, 131))
    seed(store, *(hold("101", i) for i in ids))
    node, summary, requests = run_pass(client, smartlead({"101": ids}))
    assert requests == [("101", "0"), ("101", "100")]  # stopped on the short second page
    assert node == PING and summary["counts"]["ok"] == 1 and summary["counts"]["missing"] == 0


def test_resume_left_over_alerts_in_report_mode_and_is_queued_with_apply(store):
    client = client_for(store)
    seed(store, hold("101", 1, "released"), hold("202", 7))
    vendor = smartlead({"101": [1], "202": [7]})
    node, summary, _ = run_pass(client, vendor)
    assert node == ALERT and summary["problems"] == ["101"]
    assert summary["counts"]["resume"] == 1 and summary["counts"]["queued"] == 0
    assert store.hold_outbox() == []  # report only wrote nothing
    node, summary, _ = run_pass(client, vendor, applied=True)
    assert node == PING and summary["counts"]["queued"] == 1
    [item] = store.hold_outbox("pending")
    assert item.request["path"] == "/campaigns/101/leads/1/resume"
    node, summary, _ = run_pass(client, vendor, applied=True)  # resume still in flight
    assert node == PING and summary["counts"]["in_flight"] == 1
    assert summary["counts"]["queued"] == 0


def test_a_missing_pause_or_a_failed_page_alerts_and_writes_nothing(store):
    client = client_for(store)
    ids = list(range(1, 151))
    seed(store, hold("101", 1), *(hold("202", i, "released") for i in ids))
    node, summary, requests = run_pass(
        client, smartlead({"101": [], "202": ids}, fail_at=("202", 100)), applied=True
    )
    assert node == ALERT and summary["problems"] == ["101", "202"]
    assert summary["counts"]["missing"] == 1 and summary["counts"]["read_failed"] == 1
    assert requests[-1] == ("202", "100")  # no page asked for after the refusal
    assert store.hold_outbox() == []  # 202's resumes were never queued from half a read


def test_a_read_the_service_finds_incomplete_is_reported_not_applied(store):
    client = client_for(store)
    seed(store, hold("101", 1, "released"))

    def lying(path, query):  # total_leads moves between pages
        offset = int(query["offset"])
        rows = [{"status": "PAUSED", "lead": {"id": offset + i}} for i in range(1, 101)]
        return {"statusCode": 200, "body": {"total_leads": 300 + offset, "data": rows}}

    node, summary, _ = run_pass(client, lying, applied=True)
    assert node == ALERT and summary["counts"]["incomplete"] == 1
    assert store.hold_outbox() == []


def test_nothing_to_read_still_pings_and_holds_off_stops(store):
    assert run_pass(client_for(store), smartlead({}))[0] == PING
    bare = TestClient(create_app(store, api_token=TOKEN))
    assert run_pass(bare, smartlead({}))[0] == STOP


def test_alert_carries_counts_and_campaign_ids_only():
    body = NODES[ALERT]["parameters"]["jsonBody"]
    assert "counts: $json.counts" in body and "campaigns: $json.problems" in body
    # only the summary's own fields reach the alert: no lead ids, no e-mails
    assert set(re.findall(r"\$json\.(\w+)", body)) == {"applied", "counts", "problems"}
    assert NODES[ALERT]["onError"] == "continueRegularOutput"
