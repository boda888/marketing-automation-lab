"""Reviewer stage and the generator -> reviewer pipeline, fictional .example data only."""

import json
from datetime import UTC, date, datetime

import pytest
from personalize import (
    REVIEW_SCHEMA,
    REVIEWER_SYSTEM,
    Campaign,
    Decision,
    Fact,
    FactKind,
    FakeLLMClient,
    LLMError,
    LLMResponse,
    Outcome,
    numbers_in,
    parse_review,
    personalise,
    review_line,
    unsupported_numbers,
)

TODAY = date(2026, 11, 30)

HIRING = Fact(
    id="sig-1",
    kind=FactKind.SIGNAL,
    text="Northwind Freight is hiring three customs brokers in Rotterdam",
    source_url="https://careers.northwind-freight.example/jobs/customs-broker",
    observed_at=datetime(2026, 11, 20, tzinfo=UTC),
    occurred_on=date(2026, 11, 18),
)
HEADCOUNT = Fact(
    id="enr-1",
    kind=FactKind.ENRICHMENT,
    text="Headcount 1,200 in November 2026",
    source_url="https://data.provider.example/companies/northwind-freight",
    observed_at=datetime(2026, 11, 25, tzinfo=UTC),
)
CAMPAIGN = Campaign(
    id="nl-logistics-q4",
    campaign_geography="Netherlands",
    segment_line="Most Netherlands freight forwarders we talk to are rebuilding customs ops.",
)


def line_decision(line, ids=("sig-1",)):
    return Decision(Outcome.LINE, line, tuple(ids), ())


def verdict(v="supported", claims=(), reason="Matches the hiring post.", stop="end_turn"):
    body = {"verdict": v, "unsupported_claims": list(claims), "reason": reason}
    return LLMResponse(json.dumps(body), stop, input_tokens=120, output_tokens=20)


def gen_answer(line, ids=("sig-1",)):
    body = {
        "status": "line",
        "line": line,
        "cited_fact_ids": list(ids),
        "campaign_geography": "Netherlands",
    }
    return LLMResponse(json.dumps(body), "end_turn", input_tokens=300, output_tokens=40)


# --- numbers -------------------------------------------------------------------------


def test_numbers_are_canonicalised():
    assert numbers_in("Three brokers, 1,200 staff, 12.5% growth in 2026.") == {
        "3",
        "1200",
        "12.5",
        "2026",
    }


def test_one_is_idiom_not_a_number():
    assert numbers_in("One of the few forwarders") == set()


def test_number_word_matches_digit_in_fact_and_back():
    assert unsupported_numbers("Saw you're hiring 3 customs brokers.", [HIRING]) == ()
    assert unsupported_numbers("Congrats on reaching twelve hundred staff.", [HEADCOUNT]) == ("12",)


def test_invented_count_is_caught_without_a_reviewer_call():
    client = FakeLLMClient([])
    result = review_line(
        client, line_decision("Saw you're hiring five customs brokers."), [HIRING], CAMPAIGN
    )
    assert result.decision.outcome is Outcome.SEGMENT
    assert result.decision.first_line == CAMPAIGN.segment_line
    assert result.decision.reasons == ("unsupported_number:5",)
    assert client.calls == [] and result.llm_calls == 0


def test_number_from_an_uncited_fact_does_not_count():
    # 1,200 is in a fact the model was given but did not cite.
    decision = line_decision("Hiring three brokers at 1,200 people is a big step.")
    result = review_line(FakeLLMClient([]), decision, [HIRING, HEADCOUNT], CAMPAIGN)
    assert result.decision.reasons == ("unsupported_number:1200",)


# --- reviewer call -------------------------------------------------------------------


def test_supported_line_passes_and_reviewer_sees_only_line_and_cited_facts():
    client = FakeLLMClient([verdict()])
    decision = line_decision("Saw you're hiring three customs brokers.")
    result = review_line(client, decision, [HIRING, HEADCOUNT], CAMPAIGN)
    assert result.decision == decision
    assert (result.llm_calls, result.input_tokens, result.output_tokens) == (1, 120, 20)
    sent = json.loads(client.calls[0]["user"])
    assert sent == {
        "line": decision.first_line,
        "cited_facts": [{"id": "sig-1", "text": HIRING.text}],
    }
    assert client.calls[0]["schema"] == REVIEW_SCHEMA


def test_unsupported_verdict_falls_back_to_segment_with_claims():
    client = FakeLLMClient([verdict("Unsupported", ["expanding to Germany"])])
    decision = line_decision("Hiring three brokers as you expand to Germany.")
    result = review_line(client, decision, [HIRING], CAMPAIGN)
    assert result.decision.outcome is Outcome.SEGMENT
    assert result.decision.reasons == ("reviewer_unsupported", "claim:expanding to Germany")


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (verdict(stop="refusal"), "reviewer_unusable:incomplete_output:stop_reason='refusal'"),
        (LLMResponse("not json", "end_turn"), "reviewer_unusable:not_json"),
        (verdict("unsupported", []), "reviewer_unusable:verdict_contradicts_claims"),
        (verdict("supported", ["x"]), "reviewer_unusable:verdict_contradicts_claims"),
        (verdict("maybe"), "reviewer_unusable:bad_verdict"),
    ],
)
def test_unusable_reviewer_answer_goes_to_review(response, reason):
    decision = line_decision("Saw you're hiring three customs brokers.")
    result = review_line(FakeLLMClient([response]), decision, [HIRING], CAMPAIGN)
    assert result.decision.outcome is Outcome.REVIEW
    assert result.decision.first_line is None
    assert result.decision.reasons == (reason,)


def test_reviewer_transport_error_goes_to_review():
    decision = line_decision("Saw you're hiring three customs brokers.")
    result = review_line(FakeLLMClient([LLMError("503")]), decision, [HIRING], CAMPAIGN)
    assert result.decision.reasons == ("reviewer_error:503",)
    assert result.llm_calls == 1


def test_non_line_decisions_are_not_reviewed():
    client = FakeLLMClient([])
    seg = Decision(Outcome.SEGMENT, CAMPAIGN.segment_line, (), ("no_hook_found",))
    assert review_line(client, seg, [HIRING], CAMPAIGN).decision is seg
    assert client.calls == []


def test_parse_review_rejects_extra_keys():
    text = json.dumps({"verdict": "supported", "unsupported_claims": [], "reason": "", "score": 1})
    assert parse_review(text, "end_turn") == (None, "wrong_keys")


def test_reviewer_prompt_names_every_schema_field():
    for name in REVIEW_SCHEMA["properties"]:
        assert f"`{name}`" in REVIEWER_SYSTEM
    assert REVIEW_SCHEMA["additionalProperties"] is False
    assert "maxLength" not in json.dumps(REVIEW_SCHEMA)


# --- pipeline ------------------------------------------------------------------------


def test_pipeline_ships_reviewed_line_and_sums_usage():
    result = personalise(
        FakeLLMClient([gen_answer("Saw you're hiring three customs brokers.")]),
        FakeLLMClient([verdict()]),
        [HIRING],
        CAMPAIGN,
        company="Northwind Freight",
        today=TODAY,
    )
    assert result.decision.outcome is Outcome.LINE
    assert (result.llm_calls, result.input_tokens, result.output_tokens) == (2, 420, 60)


def test_pipeline_catches_an_invented_count_that_passed_guard_and_qa():
    reviewer = FakeLLMClient([])
    result = personalise(
        FakeLLMClient([gen_answer("Saw you're hiring five customs brokers.")]),
        reviewer,
        [HIRING],
        CAMPAIGN,
        company="Northwind Freight",
        today=TODAY,
    )
    assert result.decision.outcome is Outcome.SEGMENT
    assert result.decision.reasons == ("unsupported_number:5",)
    assert reviewer.calls == [] and result.llm_calls == 1


def test_pipeline_with_no_usable_facts_calls_nobody():
    stale = Fact(
        id="sig-9",
        kind=FactKind.SIGNAL,
        text="Raised a Series A",
        source_url="https://news.example/series-a",
        observed_at=datetime(2023, 1, 5, tzinfo=UTC),
    )
    gen, rev = FakeLLMClient([]), FakeLLMClient([])
    result = personalise(gen, rev, [stale], CAMPAIGN, company="Northwind Freight", today=TODAY)
    assert result.decision.reasons == ("no_usable_facts",)
    assert gen.calls == [] and rev.calls == [] and result.llm_calls == 0
