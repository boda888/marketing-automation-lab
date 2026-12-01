"""POST /v1/first-line with scripted fake model clients, fictional .example data only."""

import json
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from personalize import ContractError, FakeLLMClient, LLMError, LLMResponse
from personalize import api as api_mod
from personalize.api import FirstLineService, create_app

NOW = datetime(2026, 11, 30, 18, 0, tzinfo=UTC)
TOKEN = "api-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}

CAMPAIGN = {
    "id": "nl-logistics-q4",
    "campaign_geography": "Netherlands",
    "segment_line": "Most Netherlands freight forwarders we talk to are rebuilding customs ops.",
    "other_geographies": ["Germany", "United States"],
}
HIRING = {
    "id": "sig-1",
    "kind": "signal",
    "text": "Northwind Freight is hiring three customs brokers in Rotterdam",
    "source_url": "https://careers.northwind-freight.example/jobs/customs-broker",
    "observed_at": "2026-11-20T09:00:00+00:00",
    "occurred_on": "2026-11-18",
}
HOMEPAGE = {
    "id": "enr-1",
    "kind": "enrichment",
    "text": "Headcount 140",
    "source_url": "https://northwind-freight.example/",
    "observed_at": "2026-11-25T00:00:00",
}


def row(**extra):
    body = {"row_id": "r-1", "company": "Northwind Freight", "campaign": CAMPAIGN}
    body["facts"] = [HIRING, HOMEPAGE]
    body.update(extra)
    return body


def gen_answer(line="Saw you're hiring three customs brokers in Rotterdam.", ids=("sig-1",)):
    record = {
        "status": "line",
        "line": line,
        "cited_fact_ids": list(ids),
        "campaign_geography": "Netherlands",
    }
    return LLMResponse(json.dumps(record), "end_turn", 320, 40)


def verdict(v="supported", claims=()):
    body = {"verdict": v, "unsupported_claims": list(claims), "reason": "Checked."}
    return LLMResponse(json.dumps(body), "end_turn", 140, 20)


def make(gen=None, rev=None, token=TOKEN, configured=True):
    gen = gen if gen is not None else FakeLLMClient([])
    rev = rev if rev is not None else FakeLLMClient([])
    service = FirstLineService(
        gen if configured else None, rev if configured else None, clock=lambda: NOW
    )
    return gen, rev, TestClient(create_app(service, api_token=token))


def test_line_ships_with_dropped_facts_and_summed_usage():
    gen, rev, client = make(FakeLLMClient([gen_answer()]), FakeLLMClient([verdict()]))
    r = client.post("/v1/first-line", json=row(), headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert body["outcome"] == "line"
    assert body["first_line"] == "Saw you're hiring three customs brokers in Rotterdam."
    assert body["cited_fact_ids"] == ["sig-1"]
    assert body["row_id"] == "r-1" and body["campaign_id"] == "nl-logistics-q4"
    assert body["today"] == "2026-11-30"  # from the service clock
    assert body["dropped_facts"] == [{"fact_id": "enr-1", "reasons": ["no_evidence_url"]}]
    assert body["usage"] == {"llm_calls": 2, "input_tokens": 460, "output_tokens": 60}
    # the homepage fact never reached the model
    assert "enr-1" not in gen.calls[0]["user"]
    assert len(rev.calls) == 1


def test_no_usable_facts_gives_segment_line_without_any_call():
    gen, rev, client = make()
    r = client.post("/v1/first-line", json=row(facts=[HOMEPAGE]), headers=AUTH)
    body = r.json()
    assert r.status_code == 200 and body["outcome"] == "segment"
    assert body["first_line"] == CAMPAIGN["segment_line"]
    assert body["reasons"] == ["no_usable_facts"]
    assert body["usage"]["llm_calls"] == 0
    assert gen.calls == [] and rev.calls == []


def test_no_usable_facts_needs_no_model_even_when_none_configured():
    _, _, client = make(configured=False)
    r = client.post("/v1/first-line", json=row(facts=[]), headers=AUTH)
    assert r.status_code == 200 and r.json()["outcome"] == "segment"


def test_usable_facts_without_a_model_is_503_never_a_silent_segment_line():
    _, _, client = make(configured=False)
    r = client.post("/v1/first-line", json=row(), headers=AUTH)
    assert r.status_code == 503
    assert r.json()["reason"] == "no_model" and r.json()["row_id"] == "r-1"
    assert client.get("/healthz").json()["model_configured"] is False


def test_unsupported_claim_goes_to_segment_line():
    _, _, client = make(
        FakeLLMClient([gen_answer()]),
        FakeLLMClient([verdict("unsupported", ["in Rotterdam"])]),
    )
    body = client.post("/v1/first-line", json=row(), headers=AUTH).json()
    assert body["outcome"] == "segment" and body["first_line"] == CAMPAIGN["segment_line"]


def test_model_failure_goes_to_review_with_200():
    _, rev, client = make(FakeLLMClient([LLMError("timeout")]))
    r = client.post("/v1/first-line", json=row(), headers=AUTH)
    assert r.status_code == 200
    assert r.json()["outcome"] == "review" and r.json()["first_line"] is None
    assert r.json()["reasons"] == ["llm_error:timeout"]
    assert rev.calls == []


def test_qa_failure_goes_to_review():
    bad = gen_answer("Saw you're hiring three customs brokers in Germany.")
    _, _, client = make(FakeLLMClient([bad]))
    body = client.post("/v1/first-line", json=row(), headers=AUTH).json()
    assert body["outcome"] == "review"
    assert "other_geography:Germany" in body["reasons"]


def test_today_pins_recency_for_replays():
    # 2027-06-30 is more than 180 days after the hiring fact -> stale -> no call
    gen, _, client = make()
    body = client.post("/v1/first-line", json=row(today="2027-06-30"), headers=AUTH).json()
    assert body["outcome"] == "segment" and body["today"] == "2027-06-30"
    assert {"fact_id": "sig-1", "reasons": ["stale"]} in body["dropped_facts"]
    assert gen.calls == []


def test_campaign_banned_phrases_override_and_default():
    line = "Quick question: you're hiring three customs brokers in Rotterdam."
    _, _, client = make(FakeLLMClient([gen_answer(line)]))
    body = client.post("/v1/first-line", json=row(), headers=AUTH).json()
    assert body["outcome"] == "review" and "banned:quick question" in body["reasons"]

    campaign = dict(CAMPAIGN, banned_phrases=[])
    _, _, client = make(FakeLLMClient([gen_answer(line)]), FakeLLMClient([verdict()]))
    body = client.post("/v1/first-line", json=row(campaign=campaign), headers=AUTH).json()
    assert body["outcome"] == "line"


def test_contract_error_is_500_with_problems(monkeypatch):
    def broken(*args, **kwargs):
        raise ContractError(("schema_field_not_in_prompt:line",))

    monkeypatch.setattr(api_mod, "personalise", broken)
    _, _, client = make()
    r = client.post("/v1/first-line", json=row(), headers=AUTH)
    assert r.status_code == 500
    assert r.json() == {
        "row_id": "r-1",
        "outcome": "error",
        "reason": "contract",
        "problems": ["schema_field_not_in_prompt:line"],
    }


@pytest.mark.parametrize(
    "patch",
    [
        {"company": ""},
        {"campaign": dict(CAMPAIGN, campaign_geography="")},
        {"campaign": dict(CAMPAIGN, max_words=500)},
        {"facts": [dict(HIRING, kind="rumour")]},
        {"facts": [HIRING] * (api_mod.MAX_FACTS + 1)},
        {"facts": [dict(HIRING, text="x" * (api_mod.MAX_FACT_CHARS + 1))]},
    ],
)
def test_malformed_rows_are_422_and_never_reach_the_model(patch):
    gen, _, client = make(FakeLLMClient([gen_answer()]))
    r = client.post("/v1/first-line", json=row(**patch), headers=AUTH)
    assert r.status_code == 422
    assert gen.calls == []


def test_bearer_token_required():
    gen, _, client = make(FakeLLMClient([gen_answer()]))
    assert client.post("/v1/first-line", json=row()).status_code == 401
    wrong = {"Authorization": "Bearer nope"}
    assert client.post("/v1/first-line", json=row(), headers=wrong).status_code == 401
    assert gen.calls == []
    assert client.get("/healthz").json()["ok"] is True


def test_naive_observed_at_is_read_as_utc():
    fact = dict(HIRING, occurred_on=None, observed_at="2026-11-20T09:00:00")
    gen, _, client = make(FakeLLMClient([gen_answer()]), FakeLLMClient([verdict()]))
    body = client.post("/v1/first-line", json=row(facts=[fact]), headers=AUTH).json()
    assert body["outcome"] == "line"
    sent = json.loads(gen.calls[0]["user"])
    assert sent["facts"][0]["date"] == "2026-11-20"
