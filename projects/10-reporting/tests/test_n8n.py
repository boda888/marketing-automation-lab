"""n8n/weekly-report.json checked against the service (structure only, no live n8n).

The Code node's JavaScript is run under Node.js with `$` / `$input` stand-ins fed the demo
events as Postgres rows; its output is posted to the FastAPI app, and the IF nodes' rules
pick the branch.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from reporting.api import create_app
from reporting.cli import read_jsonl

ROOT = Path(__file__).resolve().parents[1]
WF = json.loads((ROOT / "n8n" / "weekly-report.json").read_text())
NODES = {n["name"]: n for n in WF["nodes"]}
EVENTS = read_jsonl(ROOT / "examples" / "demo-events.jsonl")
TOKEN = "demo-report-token-0123456789"
NODE = shutil.which("node")

TRIGGER = "Every Monday 07:00"
EVENTS_NODE = "Load raw events"
SPEND_NODE = "Load spend lines"
BUILD = "Build report request"
HTTP = "Build report (POST /v1/report)"
COMPUTED = "Report computed?"
CLEAN = "Report clean?"
POST = "Post weekly report"
ALERT = "Alert: report needs review"
STOP = "Stop: report request refused"


def targets(name, output=0):
    main = WF["connections"].get(name, {}).get("main", [])
    return [link["node"] for link in main[output]] if output < len(main) else []


def test_linear_chain_and_branches():
    chain = [TRIGGER, "Config", EVENTS_NODE, SPEND_NODE, BUILD, HTTP, COMPUTED]
    for a, b in zip(chain, chain[1:], strict=False):
        assert targets(a) == [b]
    assert targets(COMPUTED, 0) == [CLEAN] and targets(COMPUTED, 1) == [STOP]
    assert targets(CLEAN, 0) == [POST] and targets(CLEAN, 1) == [ALERT]


def test_schedule_runs_in_the_report_timezone():
    (rule,) = NODES[TRIGGER]["parameters"]["rule"]["interval"]
    assert (rule["field"], rule["triggerAtDay"], rule["triggerAtHour"]) == ("weeks", [1], 7)
    cfg = {
        a["name"]: a["value"] for a in NODES["Config"]["parameters"]["assignments"]["assignments"]
    }
    assert WF["settings"]["timezone"] == cfg["tz"]
    for key in ("as_of", "spend_start", "spend_end"):
        assert f"setZone('{cfg['tz']}')" in cfg[key]
    assert WF["settings"]["errorWorkflow"]


def test_postgres_reads_run_once_with_query_parameters():
    for name in (EVENTS_NODE, SPEND_NODE):
        node = NODES[name]
        assert node["executeOnce"] is True
        p = node["parameters"]
        assert p["operation"] == "executeQuery"
        assert "$1" in p["query"] and "{{" not in p["query"]  # values only as parameters
        assert p["options"]["queryReplacement"].startswith("=")
    assert NODES[SPEND_NODE]["alwaysOutputData"] is True
    # straddling lines must reach the service (it refuses them); the query must not hide them
    q = NODES[SPEND_NODE]["parameters"]["query"]
    assert "end_date >= $1" in q and "start_date <= $2" in q


def test_http_node_reports_status_instead_of_failing():
    node = NODES[HTTP]
    assert node["retryOnFail"] is False
    resp = node["parameters"]["options"]["response"]["response"]
    assert resp["fullResponse"] is True and resp["neverError"] is True
    assert node["parameters"]["url"].endswith("/v1/report")
    assert node["parameters"]["genericAuthType"] == "httpHeaderAuth"
    assert NODES[STOP]["type"] == "n8n-nodes-base.stopAndError"


def run_build_js(event_rows, spend_rows, cfg):
    js = NODES[BUILD]["parameters"]["jsCode"]
    wrapped = (
        "const data = JSON.parse(process.argv[1]);\n"
        "const wrap = (rows) => rows.map((json) => ({ json }));\n"
        "const $ = (name) => ({ first: () => ({ json: data.cfg }),\n"
        "  all: () => wrap(name === 'Load raw events' ? data.events : data.spend) });\n"
        "const out = (() => {\n" + js + "\n})();\n"
        "console.log(JSON.stringify(out));\n"
    )
    payload = json.dumps({"events": event_rows, "spend": spend_rows, "cfg": cfg})
    done = subprocess.run(
        [NODE, "-e", wrapped, payload], capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


CFG = {
    "as_of": "2026-12-02T00:00:00.000+01:00",
    "tz": "Europe/Amsterdam",
    "group_by": "segment,signal",
    "maturity_days": 14,
    "spend_start": "2026-11-01",
    "spend_end": "2026-11-30",
}
LINE = {
    "source": "inv-2026-11",
    "item": "sequencer plan",
    "amount": "90.00",
    "currency": "EUR",
    "start": "2026-11-01",
    "end": "2026-11-30",
    "campaign": None,
}


def branch(response):
    """Mirror of the two IF nodes: statusCode === 200, then body.ok is true."""
    if response.status_code != 200:
        return STOP
    return POST if response.json()["ok"] is True else ALERT


@pytest.mark.skipif(NODE is None, reason="Node.js not installed")
def test_demo_week_through_code_node_service_and_branches():
    client = TestClient(create_app(api_token=TOKEN))
    auth = {"Authorization": f"Bearer {TOKEN}"}
    rows = [{"payload": e} for e in EVENTS]

    (item,) = run_build_js(rows, [LINE], CFG)
    body = item["json"]
    assert body["by"] == ["segment", "signal"] and len(body["events"]) == len(EVENTS)
    r = client.post("/v1/report", json=body, headers=auth)
    # one CRM meeting (mtg-101) from the November send cohort; the canceled one is no booking
    cost = r.json()["cost"]
    assert (cost["status"], cost["cost_per_crm_meeting_booked"]) == ("ok", "90.00")
    assert branch(r) == POST

    # an empty spend table still yields one (empty) item from alwaysOutputData
    (item,) = run_build_js(rows, [{}], CFG)
    r = client.post("/v1/report", json=item["json"], headers=auth)
    assert r.json()["cost"]["status"] == "no_spend"
    assert branch(r) == ALERT

    # an annual licence straddling the month is refused by the service -> review, not posted
    annual = LINE | {"item": "data licence", "start": "2026-01-01", "end": "2026-12-31"}
    (item,) = run_build_js(rows, [LINE, annual], CFG)
    r = client.post("/v1/report", json=item["json"], headers=auth)
    assert "cost per meeting not computed: incomplete_spend" in r.json()["alerts"]
    assert branch(r) == ALERT

    # a wrong token is a configuration fault: stop, the error workflow alerts
    r = client.post("/v1/report", json=item["json"])
    assert branch(r) == STOP
