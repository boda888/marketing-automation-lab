"""n8n/hold-reconcile-lemlist.json checked against the service (structure only, no live n8n).

Same method as test_n8n_hold_reconcile.py: the pagination stop rule and the Code / IF
nodes are mirrored in Python and fed a fake lemlist's pages (bare lists of leads, no
total) and the lemlist reconcile routes' real answers. No lemlist API is called.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from calls import CallStore
from calls.api import create_app
from calls.hold import Hold, HoldPlanner, SequenceRef
from calls.lemlist_paused import PAGE_LIMIT
from fastapi.testclient import TestClient
from test_n8n_hold_reconcile import campaign_result, collect, summarize

ROOT = Path(__file__).resolve().parents[1]
WF = json.loads((ROOT / "n8n" / "hold-reconcile-lemlist.json").read_text())
SMARTLEAD_WF = json.loads((ROOT / "n8n" / "hold-reconcile-smartlead.json").read_text())
NODES = {n["name"]: n for n in WF["nodes"]}

TRIGGER = "Every 6 hours"
LIST = "List campaigns (GET /v1/calls/holds/reconcile/lemlist/campaigns)"
LISTED = "Listed?"
ANY = "Any campaign?"
SPLIT = "One item per campaign"
LOOP = "Loop over campaigns"
READ = "Read paused pages (lemlist GET /campaigns/{id}/leads/?state=paused)"
COLLECT = "Collect pages"
COMPLETE = "Read complete?"
RECON = "Reconcile (POST /v1/calls/holds/reconcile/lemlist)"
RESULT = "Campaign result"
SUMMARY = "Summarize"
CLEAN = "Reconcile clean?"
ALERT = "Alert: hold reconcile needs a look"
PING = "Heartbeat ok (POST /v1/watchdog/checks/calls-hold-reconcile-lemlist/ping)"
STOP = "Stop: hold reconcile refused"
TOKEN = "api-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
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
    assert targets(ANY, 0) == [SPLIT] and targets(ANY, 1) == [PING]
    assert targets(LOOP, 0) == [SUMMARY] and targets(LOOP, 1) == [READ]
    assert targets(COMPLETE, 0) == [RECON] and targets(COMPLETE, 1) == [RESULT]
    assert targets(CLEAN, 0) == [PING] and targets(CLEAN, 1) == [ALERT]
    assert targets(STOP) == [] and targets(PING) == []
    assert NODES[LOOP]["parameters"]["batchSize"] == 1
    assert NODES[PING]["executeOnce"] is True
    assert WF["settings"]["errorWorkflow"]
    assert config()["apply"] is False  # report only until the owner turns it on
    assert config()["lemlist_url"] == "https://api.lemlist.com/api"


def test_its_own_workflow_and_watchdog_check_not_the_smartlead_ones():
    assert WF["name"] != SMARTLEAD_WF["name"]
    assert not {n["id"] for n in WF["nodes"]} & {n["id"] for n in SMARTLEAD_WF["nodes"]}
    assert "calls-hold-reconcile-lemlist/ping" in NODES[PING]["parameters"]["url"]
    assert "calls-hold-reconcile-lemlist {" in NODES[PING]["notes"]
    assert "smartlead" not in json.dumps(WF["connections"]).lower()
    for node in WF["nodes"]:  # every URL and body points at lemlist or the lab
        for v in node["parameters"].values():
            if isinstance(v, str):
                assert "smartlead" not in v.lower(), node["name"]


def test_service_calls_are_authenticated_and_unretried():
    for name in (LIST, RECON, PING):
        node = NODES[name]
        assert node["parameters"]["genericAuthType"] == "httpHeaderAuth"
        assert node["retryOnFail"] is False
    assert NODES[LIST]["parameters"]["url"].endswith("/v1/calls/holds/reconcile/lemlist/campaigns")
    assert NODES[RECON]["parameters"]["url"].endswith("/v1/calls/holds/reconcile/lemlist")
    assert "as_of" not in NODES[RECON]["parameters"]["jsonBody"]


def test_lemlist_read_uses_a_basic_auth_credential_and_offset_pages():
    node = NODES[READ]
    p = node["parameters"]
    assert p["authentication"] == "genericCredentialType"
    assert p["genericAuthType"] == "httpBasicAuth"  # empty user, key as password
    assert "User empty, Password = the lemlist API key" in node["notes"]
    assert p["url"] == "={{ $('Config').first().json.lemlist_url + $json.request.path }}"
    assert node["retryOnFail"] is False and node["onError"] == "continueRegularOutput"
    pg = pagination()
    [param] = pg["parameters"]["parameters"]
    assert (param["type"], param["name"]) == ("qs", "offset")
    assert param["value"] == f"={{{{ $pageCount * {PAGE_LIMIT} }}}}"
    assert pg["paginationCompleteWhen"] == "other" and pg["limitPagesFetched"] is True
    assert pg["maxRequests"] <= 500  # the route takes at most 500 pages


def complete(response):
    """Mirror of the lemlist completeExpression: no total, so only a short page ends it."""
    body = response.get("body")
    return response["statusCode"] != 200 or not isinstance(body, list) or len(body) < PAGE_LIMIT


def test_mirror_matches_the_expression():
    expr = pagination()["completeExpression"]
    assert expr == (
        "={{ $response.statusCode !== 200 || !Array.isArray($response.body) || "
        f"$response.body.length < {PAGE_LIMIT} }}}}"
    )
    assert "total" not in expr  # lemlist pages carry none


@pytest.mark.parametrize(
    ("response", "done"),
    [
        ({"statusCode": 200, "body": [{}] * 100}, False),  # full page: ask for the next
        ({"statusCode": 200, "body": [{}] * 40}, True),
        ({"statusCode": 200, "body": []}, True),  # the empty page after a full last one
        ({"statusCode": 200, "body": {"data": [{}] * 100}}, True),  # not a list: stop
        ({"statusCode": 429, "body": [{}] * 100}, True),
    ],
)
def test_pagination_stops_on_a_short_page_a_non_list_or_a_refusal(response, done):
    assert complete(response) is done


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


def hold(campaign, n, state="held"):
    ref = SequenceRef("lemlist", campaign, f"lea_{n}")
    ended = NOW - timedelta(hours=2) if state != "held" else None
    return Hold("t-1", ref, NOW - timedelta(hours=3), NOW + timedelta(days=2), state, ended)


def lemlist(paused, fail_at=None, shift_at=None):
    """A fake lemlist: `paused[campaign]` = lead numbers, served as bare lists.

    `shift_at` = (campaign, offset): from that page on, a newly paused lead sits ahead of
    the rest, so offset paging repeats a lead (the set moved under the read)."""

    def get(path, query):
        campaign = path.split("/")[2]
        offset = int(query["offset"])
        assert query["state"] == "paused"
        if fail_at == (campaign, offset):
            return {"statusCode": 500, "body": "<html>error</html>"}
        ns = list(paused.get(campaign, []))
        if shift_at and shift_at[0] == campaign and offset >= shift_at[1]:
            ns = [999, *ns]
        rows = [{"_id": f"lea_{n}", "email": f"l{n}@acme.example", "isPaused": True}
                for n in ns[offset : offset + int(query["limit"])]]  # fmt: skip
        return {"statusCode": 200, "body": rows}

    return get


def run_pass(client, vendor, applied=False):
    """One run of the workflow; returns (last node, summary or None, page requests made)."""
    listed = client.get(
        "/v1/calls/holds/reconcile/lemlist/campaigns",
        params={"ended_within_days": config()["ended_within_days"]},
        headers=AUTH,
    )
    if listed.status_code != 200:
        return STOP, None, []
    body = listed.json()
    if not body["count"] > 0:
        return PING, None, []
    results, requests = [], []
    for campaign in body["campaigns"]:
        responses, page_count = [], 0
        while True:
            query = {**campaign["request"]["query"], "offset": str(page_count * PAGE_LIMIT)}
            requests.append((campaign["campaign_id"], query["offset"]))
            r = vendor(campaign["request"]["path"], query)
            responses.append(r)
            page_count += 1
            if page_count >= pagination()["maxRequests"] or complete(r):
                break
        item = collect(campaign["campaign_id"], responses)
        if item["read_ok"]:
            answer = client.post(
                "/v1/calls/holds/reconcile/lemlist",
                json={"campaign_id": item["campaign_id"], "pages": item["pages"],
                      "apply": applied},
                headers=AUTH,
            )  # fmt: skip
            item = {"statusCode": answer.status_code, "body": answer.json()}
        results.append(campaign_result(campaign["campaign_id"], item))
    summary = summarize(results, applied)
    return (PING if summary["ok"] else ALERT), summary, requests


def test_a_full_last_page_is_followed_by_the_empty_one_and_the_pass_pings(store):
    client = client_for(store)
    ns = list(range(1, 201))  # exactly two full pages
    seed(store, *(hold("cam_A", n) for n in ns))
    node, summary, requests = run_pass(client, lemlist({"cam_A": ns}))
    assert requests == [("cam_A", "0"), ("cam_A", "100"), ("cam_A", "200")]
    assert node == PING and summary["counts"]["ok"] == 1 and summary["counts"]["missing"] == 0


def test_resume_alerts_in_report_mode_and_is_queued_as_lemlist_start_with_apply(store):
    client = client_for(store)
    seed(store, hold("cam_A", 1, "released"), hold("cam_B", 7))
    vendor = lemlist({"cam_A": [1], "cam_B": [7]})
    node, summary, _ = run_pass(client, vendor)
    assert node == ALERT and summary["problems"] == ["cam_A"]
    assert summary["counts"]["resume"] == 1 and store.hold_outbox() == []
    node, summary, _ = run_pass(client, vendor, applied=True)
    assert node == PING and summary["counts"]["queued"] == 1
    [item] = store.hold_outbox("pending")
    assert item.request["path"] == "/leads/start/lea_1"
    assert item.request["query"]["campaignId"] == "cam_A"


def test_a_missing_pause_or_a_failed_page_alerts_and_writes_nothing(store):
    client = client_for(store)
    ns = list(range(1, 151))
    seed(store, hold("cam_A", 1), *(hold("cam_B", n, "released") for n in ns))
    node, summary, requests = run_pass(
        client, lemlist({"cam_A": [], "cam_B": ns}, fail_at=("cam_B", 100)), applied=True
    )
    assert node == ALERT and summary["problems"] == ["cam_A", "cam_B"]
    assert summary["counts"]["missing"] == 1 and summary["counts"]["read_failed"] == 1
    assert requests[-1] == ("cam_B", "100")
    assert store.hold_outbox() == []


def test_a_set_that_moved_under_offset_paging_is_refused_not_applied(store):
    client = client_for(store)
    ns = list(range(1, 151))
    seed(store, *(hold("cam_A", n, "released") for n in ns))
    node, summary, _ = run_pass(
        client, lemlist({"cam_A": ns}, shift_at=("cam_A", 100)), applied=True
    )
    assert node == ALERT and summary["counts"]["incomplete"] == 1
    assert store.hold_outbox() == []


def test_nothing_to_read_still_pings_and_holds_off_stops(store):
    assert run_pass(client_for(store), lemlist({}))[0] == PING
    bare = TestClient(create_app(store, api_token=TOKEN))
    assert run_pass(bare, lemlist({}))[0] == STOP


def test_alert_carries_counts_and_campaign_ids_only():
    body = NODES[ALERT]["parameters"]["jsonBody"]
    assert body.count("lemlist hold reconcile") == 1 and "paused at lemlist" in body
    assert set(re.findall(r"\$json\.(\w+)", body)) == {"applied", "counts", "problems"}
    assert NODES[ALERT]["onError"] == "continueRegularOutput"
