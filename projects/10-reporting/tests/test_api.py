"""POST /v1/report through FastAPI's TestClient (no server, no network); .example data."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from reporting.api import app_from_env, create_app
from reporting.cli import read_jsonl

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
EVENTS = read_jsonl(EXAMPLES / "demo-events.jsonl")
ATTRS = json.loads((EXAMPLES / "demo-leads.json").read_text())
TOKEN = "demo-report-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
AS_OF = "2026-12-02T00:00:00+00:00"


@pytest.fixture
def client():
    return TestClient(create_app(api_token=TOKEN))


def body(**over):
    return {"as_of": AS_OF, "events": EVENTS, "attributes": ATTRS, "tz": "Europe/Amsterdam"} | over


def test_demo_report_is_computed_with_funnel_text_and_ingest(client):
    r = client.post("/v1/report", json=body(), headers=AUTH)
    assert r.status_code == 200
    out = r.json()
    assert out["version"] == "0.1.0"
    assert out["funnel"]["rows"] and out["funnel"]["tz"] == "Europe/Amsterdam"
    assert out["ingest"]["duplicates"] >= 1  # the redelivered webhook in the demo
    assert out["ingest"]["unattributed"]  # the CRM meeting before any send
    assert out["text"].startswith("Cohort 2026-W")
    assert out["ok"] is True and out["alerts"] == []


def test_a_bad_event_is_an_alert_not_a_422(client):
    bad = {"source": "smartlead", "event_id": "x", "lead_key": "Unknown", "kind": "sent"}
    r = client.post("/v1/report", json=body(events=[*EVENTS, bad]), headers=AUTH)
    assert r.status_code == 200
    out = r.json()
    assert out["ok"] is False
    assert out["alerts"] == ["1 events rejected by validation"]
    assert "ALERT: 1 events rejected" in out["text"]


def test_vendor_mismatch_and_incomplete_spend_raise_alerts(client):
    agg = {
        "vendor": "smartlead",
        "campaign": "nl-logistics-q4",
        "attribution": "event_date",
        "start": "2026-11-09",
        "end": "2026-11-15",
        "tz": "Europe/Amsterdam",
        "pulled_at": "2026-12-01T00:00:00+00:00",
        "metrics": {"sent": 999},
        "reply_counting": "unique_leads",
    }
    spend = {
        "start": "2026-11-01",
        "end": "2026-11-30",
        "lines": [{"source": "inv-1", "item": "plan", "amount": "90", "currency": "EUR"}],
    }
    out = client.post("/v1/report", json=body(aggregates=[agg], spend=spend), headers=AUTH).json()
    assert out["ok"] is False
    assert any(a.startswith("smartlead nl-logistics-q4 sent: lab") for a in out["alerts"])
    assert "cost per meeting not computed: incomplete_spend" in out["alerts"]
    assert out["reconciliations"][0]["ok"] is False


def test_cost_and_ab_test_sections(client):
    spend = {
        "start": "2026-11-01",
        "end": "2026-11-30",
        "lines": [
            {
                "source": "inv-1",
                "item": "plan",
                "amount": "90",
                "currency": "EUR",
                "start": "2026-11-01",
                "end": "2026-11-30",
            }
        ],
    }
    events = [
        e | {"variant": "A" if i % 2 else "B"} if e["kind"] == "sent" else e
        for i, e in enumerate(EVENTS)
    ]
    ab = [{"metric": "reply_rate", "campaign": "nl-logistics-q4", "min_per_arm": 1}]
    out = client.post(
        "/v1/report", json=body(events=events, spend=spend, ab_tests=ab), headers=AUTH
    ).json()
    assert out["cost"]["currency"] == "EUR" and out["cost"]["spend"] == "90"
    (test,) = out["ab_tests"]
    assert [a["variant"] for a in test["arms"]] == ["A", "B"]
    assert test["comparisons"][0]["verdict"] in {"too_few_events", "no_difference_detected"}
    assert "A/B reply_rate A vs B" in out["text"]


@pytest.mark.parametrize(
    "over",
    [
        {"tz": "Mars/Olympus"},
        {"as_of": "2026-12-02T00:00:00"},
        {"by": ["country"]},
        {"aggregates": [{"vendor": "instantly"}]},
        {"ab_tests": [{"metric": "opens"}]},
        {"spend": {"start": "2026-11-30", "end": "2026-11-01"}},
    ],
)
def test_parameter_faults_are_422(client, over):
    r = client.post("/v1/report", json=body(**over), headers=AUTH)
    assert r.status_code == 422
    assert r.json()["detail"]


def test_token_is_required(client):
    assert client.post("/v1/report", json=body()).status_code == 401
    wrong = {"Authorization": "Bearer nope"}
    assert client.post("/v1/report", json=body(), headers=wrong).status_code == 401
    assert client.get("/healthz").json() == {"ok": True, "version": "0.1.0"}


def test_app_from_env_refuses_to_start_without_a_token(monkeypatch):
    monkeypatch.delenv("REPORTING_API_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="refusing"):
        app_from_env()
    monkeypatch.setenv("REPORTING_API_TOKEN", TOKEN)
    c = TestClient(app_from_env())
    assert c.post("/v1/report", json=body(), headers=AUTH).status_code == 200
