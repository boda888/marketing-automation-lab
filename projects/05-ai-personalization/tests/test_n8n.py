"""n8n/first-line-batch.json checked against the service (structure only, no live n8n).

The demo replays examples/demo-batch.json the way the workflow would: the HTTP Request
node's body expression is mirrored in Python, the request goes to the FastAPI app with
scripted fake model clients, the Decision node's item is rebuilt, the batch gate's rule is
read from its JavaScript and applied, and the Switch key picks the branch.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from personalize import ContractError, FakeLLMClient, LLMResponse, Outcome
from personalize import api as api_mod
from personalize.api import FirstLineService, create_app

ROOT = Path(__file__).resolve().parents[1]
WF = json.loads((ROOT / "n8n" / "first-line-batch.json").read_text())
NODES = {n["name"]: n for n in WF["nodes"]}
DEMO = json.loads((ROOT / "examples" / "demo-batch.json").read_text())
TOKEN = "demo-api-token-0123456789"
HTTP = "First line (generate + check)"
GATE = "Batch gate (stop on config fault)"
SWITCH = "Route by outcome"
WRITE = "Sequencer: write first line"
REVIEW = "Review queue: log row"


def targets(name, output=0):
    main = WF["connections"].get(name, {}).get("main", [])
    return [link["node"] for link in main[output]] if output < len(main) else []


def switch_values():
    rules = NODES[SWITCH]["parameters"]["rules"]["values"]
    return [r["conditions"]["conditions"][0]["rightValue"] for r in rules]


def switch_key(item):
    # mirrors: $json.http_status === 200 ? $json.outcome : 'http_' + $json.http_status
    return item.get("outcome") if item["http_status"] == 200 else f"http_{item['http_status']}"


def branch(item):
    values = switch_values()
    key = switch_key(item)
    return targets(SWITCH, values.index(key) if key in values else len(values))


def gate_outcomes():
    js = NODES[GATE]["parameters"]["jsCode"]
    (listed,) = re.findall(r"const OUTCOMES = \[([^\]]*)\]", js)
    return set(re.findall(r"'(\w+)'", listed))


def gate(items):
    """The Code node's rule: every item must be a per-row answer, else the batch stops."""
    outcomes = gate_outcomes()
    fatal = [
        i
        for i in items
        if not (
            (i["http_status"] == 200 and i.get("outcome") in outcomes) or i["http_status"] == 422
        )
    ]
    if fatal:
        raise RuntimeError(f"batch stopped: {len(fatal)} row(s)")
    return items


def scripted(rows, key):
    out = []
    for r in rows:
        for a in r[key]:
            out.append(
                LLMResponse(
                    json.dumps(a["json"]), a["stop_reason"], a["input_tokens"], a["output_tokens"]
                )
            )
    return FakeLLMClient(out)


def request_body(row):
    # mirrors the jsonBody expression; JSON.stringify drops an undefined `today`
    keys = ("row_id", "company", "campaign", "facts", "today")
    return {k: row[k] for k in keys if row.get(k) is not None}


def run_batch(service, rows):
    client = TestClient(create_app(service, api_token=TOKEN))
    items = []
    for row in rows:
        r = client.post(
            "/v1/first-line",
            json=request_body(row),
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        items.append({"http_status": r.status_code, "row_id": row["row_id"], **r.json()})
    return items


def test_http_node_never_retries_and_hands_every_status_to_the_gate():
    node = NODES[HTTP]
    assert node["retryOnFail"] is False and node["onError"] == "continueErrorOutput"
    p = node["parameters"]
    assert p["url"].endswith("/v1/first-line") and p["genericAuthType"] == "httpHeaderAuth"
    for field in ("row_id", "company", "campaign", "facts", "today"):
        assert f"{field}: $json.{field}" in p["jsonBody"]
    response = p["options"]["response"]["response"]
    assert response["fullResponse"] is True and response["neverError"] is True
    assert p["options"]["timeout"] >= 60_000  # a row is up to two model calls
    assert p["options"]["batching"]["batch"]["batchSize"] >= 1
    assert targets(HTTP, 0) == ["Decision"] and targets(HTTP, 1) == ["Alert (ops channel)"]
    assert targets("Alert (ops channel)") == ["Stop batch"]
    assert NODES["Stop batch"]["type"] == "n8n-nodes-base.stopAndError"


def test_gate_sits_before_every_write_and_the_switch_covers_every_outcome():
    assert targets("When called with rows") == ["Config"] and targets("Config") == [HTTP]
    assert targets("Decision") == [GATE] and targets(GATE) == [SWITCH]
    assert NODES[GATE]["parameters"]["mode"] == "runOnceForAllItems"
    assert gate_outcomes() == {o.value for o in Outcome}
    assert set(switch_values()) == {o.value for o in Outcome} | {"http_422"}
    assert NODES[SWITCH]["parameters"]["options"]["fallbackOutput"] == "extra"
    assert branch({"http_status": 200, "outcome": "line"}) == [WRITE]
    assert branch({"http_status": 200, "outcome": "segment"}) == [WRITE]
    assert branch({"http_status": 200, "outcome": "review"}) == [REVIEW]
    assert branch({"http_status": 422}) == [REVIEW]
    assert branch({"http_status": 200, "outcome": "something_new"}) == ["Alert (ops channel)"]
    placeholders = json.dumps(WF)
    assert "REPLACE_sequencer_write_workflow_id" in placeholders
    assert "REPLACE_review_queue_workflow_id" in placeholders


def test_demo_batch_takes_the_expected_branch_per_row():
    rows = [r["row"] for r in DEMO["rows"]]
    gen, rev = scripted(DEMO["rows"], "generator"), scripted(DEMO["rows"], "reviewer")
    items = gate(run_batch(FirstLineService(gen, rev), rows))
    for case, item in zip(DEMO["rows"], items, strict=True):
        exp = case["expect"]
        assert item["http_status"] == exp["http_status"], item["row_id"]
        if "outcome" in exp:
            assert item["outcome"] == exp["outcome"], item["row_id"]
            assert item["usage"]["llm_calls"] == exp["llm_calls"], item["row_id"]
        for fact_id, reasons in exp.get("dropped", {}).items():
            assert {"fact_id": fact_id, "reasons": reasons} in item["dropped_facts"]
        assert branch(item) == [exp["branch"]], item["row_id"]
    assert gen.script == [] and rev.script == []  # every scripted answer used, none missing
    shipped = [i["first_line"] for i in items if i.get("outcome") == "line"]
    assert shipped == ["Saw you're hiring three customs brokers in Rotterdam."]
    for i in items:
        assert "zuidkust-transport.example/offer" not in (i.get("first_line") or "")
        assert "Germany" not in (i.get("first_line") or "")


def test_service_without_model_stops_the_batch_before_any_write():
    rows = [r["row"] for r in DEMO["rows"]]
    items = run_batch(FirstLineService(None, None), rows)
    assert {i["http_status"] for i in items} >= {503}
    with pytest.raises(RuntimeError, match="batch stopped"):
        gate(items)


def test_broken_contract_stops_the_batch(monkeypatch):
    def broken(*args, **kwargs):
        raise ContractError(("missing_input:campaign_geography",))

    monkeypatch.setattr(api_mod, "personalise", broken)
    service = FirstLineService(FakeLLMClient([]), FakeLLMClient([]))
    items = run_batch(service, [DEMO["rows"][0]["row"]])
    assert items[0]["http_status"] == 500 and items[0]["reason"] == "contract"
    with pytest.raises(RuntimeError):
        gate(items)


def run_gate_js(items):
    """Execute the Code node's JavaScript with Node.js and a minimal ``$input`` stand-in."""
    js = NODES[GATE]["parameters"]["jsCode"]
    wrapped = (
        "const $input = { all: () => JSON.parse(process.argv[1]).map((json) => ({ json })) };\n"
        "try { const out = (() => {\n" + js + "\n})();\n"
        "  console.log(JSON.stringify({ ok: out.length }));\n"
        "} catch (e) { console.log(JSON.stringify({ error: e.message })); }\n"
    )
    done = subprocess.run(
        [NODE, "-e", wrapped, json.dumps(items)], capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="Node.js not installed; the Python mirror still runs")
def test_gate_javascript_agrees_with_the_mirror():
    rows = [r["row"] for r in DEMO["rows"]]
    gen, rev = scripted(DEMO["rows"], "generator"), scripted(DEMO["rows"], "reviewer")
    good = run_batch(FirstLineService(gen, rev), rows)
    assert run_gate_js(good) == {"ok": len(rows)}

    no_model = run_batch(FirstLineService(None, None), rows)
    result = run_gate_js(no_model)
    assert result["error"].startswith("first-line batch stopped before any write")
    assert "no_model" in result["error"]

    unknown = [{"http_status": 200, "outcome": "something_new", "row_id": "r-x"}]
    assert "something_new" in run_gate_js(unknown)["error"]
    assert "http_401" in run_gate_js([{"http_status": 401}])["error"]
