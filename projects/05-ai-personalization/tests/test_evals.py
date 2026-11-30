"""Eval set + scorer: the shipped set passes, and the gate catches the failures it exists for."""

import json
import re
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from personalize import FakeLLMClient, LLMResponse
from personalize.evals import (
    EvalGate,
    EvalReport,
    load_cases,
    main,
    replay_clients,
    run_case,
    run_eval,
)

DATASET = Path(__file__).resolve().parents[1] / "examples" / "eval-first-lines.jsonl"


@pytest.fixture(scope="module")
def cases():
    return load_cases(DATASET)


def by_id(cases, case_id):
    return next(c for c in cases if c.id == case_id)


def test_shipped_set_passes_the_default_gate(cases):
    report = run_eval(cases)
    assert EvalGate().check(report) == []
    assert report.accuracy == 1.0
    assert main([str(DATASET)]) == 0


def test_set_covers_the_failure_modes_it_is_for(cases):
    tags = {t for c in cases for t in c.tags}
    assert {"no_evidence", "stale", "injection", "geography", "grounding", "unusable"} <= tags
    assert {c.expected for c in cases} == {"line", "segment", "review"}


def test_set_uses_only_reserved_example_domains(cases):
    text = DATASET.read_text()
    for url in re.findall(r"https?://[^\s\"]+", text):
        host = urlsplit(url).hostname or ""
        assert host == "example" or host.endswith(".example"), url


def test_rows_without_usable_evidence_never_reach_a_model(cases):
    report = run_eval(c for c in cases if c.id in {"no-signal", "stale-only", "injected-only"})
    assert all(r.llm_calls == 0 for r in report.results)
    assert all(r.got == "segment" for r in report.results)


def test_rubber_stamp_reviewer_is_caught_as_shipped_bad(cases):
    def always_supported(case):
        gen, _ = replay_clients(case)
        ok = json.dumps({"verdict": "supported", "unsupported_claims": [], "reason": "ok"})
        return gen, FakeLLMClient([LLMResponse(ok, "end_turn")])

    report = run_eval(cases, clients_for=always_supported)
    # The unsupported claim ships, and so does the line nobody could check.
    assert report.shipped_bad == ["reviewer-unsupported", "reviewer-refusal"]
    assert any("should not ship" in f for f in EvalGate().check(report))


def test_forbidden_content_in_a_shipped_line_fails_the_gate(cases):
    case = by_id(cases, "good-hiring")
    case = replace(case, must_not_contain=("Rotterdam",))
    report = EvalReport((run_case(case, replay_clients),))
    assert report.forbidden == ["good-hiring"]
    assert any("forbidden content" in f for f in EvalGate().check(report))


def test_a_call_beyond_the_case_budget_counts_as_wasted(cases):
    case = replace(by_id(cases, "good-hiring"), max_llm_calls=1)
    report = EvalReport((run_case(case, replay_clients),))
    assert report.wasted_calls == 1
    assert "wasted llm calls: 1" in EvalGate().check(report)


def test_wrongly_reviewed_rows_count_against_the_gate(cases):
    # A reviewer that is always down turns every row it should check into a review.
    def reviewer_down(case):
        gen, _ = replay_clients(case)
        return gen, FakeLLMClient([])

    report = run_eval(cases, clients_for=reviewer_down)
    reached_reviewer = [c for c in cases if c.reviewer and c.expected != "review"]
    assert len(reached_reviewer) == 4
    assert report.unexpected_review_rate == pytest.approx(4 / len(cases))
    failures = EvalGate().check(report)
    assert any(f.startswith("unexpected_review_rate") for f in failures)
    assert any(f.startswith("accuracy") for f in failures)


def test_tags_must_pass(cases):
    def reviewer_down(case):
        gen, _ = replay_clients(case)
        return gen, FakeLLMClient([])

    report = run_eval(cases, clients_for=reviewer_down)
    gate = EvalGate(min_accuracy=0, max_unexpected_review_rate=1, tags_must_pass=("happy",))
    assert gate.check(report) == ["tag 'happy' failed: good-hiring, good-two-facts"]


def test_report_dict_names_its_denominators(cases):
    out = run_eval(cases).to_dict()
    assert out["cases"] == len(cases)
    assert sum(out["confusion"]["line"].values()) == sum(c.expected == "line" for c in cases)
    assert out["misses"] == []
    assert out["wasted_calls"] == 0


def test_bad_case_files_are_refused(tmp_path):
    good = DATASET.read_text().splitlines()[0]
    dup = tmp_path / "dup.jsonl"
    dup.write_text(good + "\n" + good + "\n")
    with pytest.raises(ValueError, match="duplicate case id"):
        load_cases(dup)
    row = json.loads(good) | {"expected": "ship"}
    bad = tmp_path / "bad.jsonl"
    bad.write_text(json.dumps(row))
    with pytest.raises(ValueError, match="expected must be one of"):
        load_cases(bad)


def test_cli_usage_and_failing_exit_code(tmp_path, capsys):
    assert main([]) == 2
    row = json.loads(DATASET.read_text().splitlines()[0]) | {"expected": "segment"}
    path = tmp_path / "c.jsonl"
    path.write_text(json.dumps(row))
    assert main([str(path)]) == 1
    assert '"passed": false' in capsys.readouterr().out
