"""MoltSets reader: plan-withheld answers are not misses, grades are context, D is never sent.

Shapes follow MoltSets' own CLI (``@moltsets/cli`` 0.3.0, generated from the vendor OpenAPI
spec; R1 note 2026-12-17). They are not recorded live responses.
"""

from datetime import UTC, datetime

import pytest
from enrichment import (
    CheckResult,
    FakeProvider,
    LeadRecord,
    MoltSetsReadError,
    ProviderResult,
    Waterfall,
    WaterfallStatus,
    assess_email,
    plan_boundary,
    read_email_lookup,
    read_validation,
)

NOW = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)
ADA = "ada@northwind.example"
BEN = "ben@northwind.example"


def ok(**results):
    return {"status": "ok", "results": results, "metadata": {"tokens_remaining": 900}}


# --- email lookups ---------------------------------------------------------------


def test_found_email_keeps_its_grade_as_context_and_the_hit_cost():
    read = read_email_lookup(ok(email=ADA, risk_score="B", type="business"), cost=1.0)
    assert (read.value, read.provider_status, read.cost) == (ADA, "risk:B", 1.0)
    assert read.withheld is None


def test_missing_grade_reads_as_f_like_the_vendor_cli():
    assert read_email_lookup(ok(email=ADA)).provider_status == "risk:F"
    assert read_email_lookup(ok(email=ADA, risk_score="")).provider_status == "risk:F"


def test_d_graded_email_is_not_an_answer():
    read = read_email_lookup(ok(email=ADA, risk_score="d"), cost=1.0)
    assert read.value is None and read.provider_status == "risk:D"
    assert read.cost == 1.0  # the hit was still billed


def test_other_email_keys_use_their_own_grade_field():
    body = ok(business_email=ADA, business_email_risk_score="A", risk_score="D")
    read = read_email_lookup(body, email_key="business_email")
    assert (read.value, read.provider_status) == (ADA, "risk:A")


def test_plain_not_found_is_a_free_miss():
    read = read_email_lookup({"status": "not_found", "results": None}, cost=1.0)
    assert read.value is None and read.withheld is None and read.cost == 0.0


def test_redacted_personal_email_is_withheld_with_the_reset_time():
    body = {
        "status": "not_found",
        "results": {"personal_email_redacted": {"reason": "cap", "retry_after": 3600}},
    }
    read = read_email_lookup(body, email_key="personal_email", cost=1.0)
    assert read.value is None and read.cost == 0.0
    assert read.withheld == "personal_email_redacted (resets in 3600 s)"


def test_metadata_plan_flags_are_withheld_reasons():
    body = {
        "status": "not_found",
        "results": {},
        "metadata": {"personal_email_restricted": True, "identity_hashes_restricted": True},
    }
    assert read_email_lookup(body).withheld == (
        "personal_email_restricted; identity_hashes_restricted"
    )


def test_false_flags_and_a_non_object_redaction_are_not_boundaries():
    flags = {"personal_email_restricted": False}
    assert plan_boundary({"personal_email_redacted": "yes"}, flags) is None
    assert plan_boundary({"personal_email_redacted": None}, {}) is None


def test_ok_without_the_asked_email_is_a_miss():
    read = read_email_lookup(ok(email=" unknown ", risk_score="A"))
    assert read.value is None and read.provider_status == "ok/no email"


@pytest.mark.parametrize(
    "body",
    [
        {"error": {"code": "insufficient_tokens"}},
        {"status": "pending", "results": None},
        {"status": "ok", "results": [ADA]},
        ["not", "an", "envelope"],
        {"status": "ok", "results": {"email": ADA, "risk_score": "Z"}},
    ],
)
def test_unreadable_bodies_raise_instead_of_guessing(body):
    with pytest.raises(MoltSetsReadError):
        read_email_lookup(body)


# --- inside a waterfall ------------------------------------------------------------


class MoltSetsStub:
    """A provider that answers with a recorded-shape envelope through the reader."""

    name = "moltsets"
    output_field = "email"
    input_sets = (("linkedin_url",),)
    paid = False
    max_cost = 1.0

    def __init__(self, body):
        self.body = body

    def lookup(self, inputs) -> ProviderResult:
        return read_email_lookup(self.body, cost=1.0)


def test_redacted_lookup_stops_the_waterfall_before_a_paid_fallback():
    body = {"status": "not_found", "results": {"personal_email_redacted": {"retry_after": 60}}}
    backup = FakeProvider("backup", "email", (("linkedin_url",),), answers={"li": ADA})
    record = LeadRecord(record_id="lead-1", fields={"linkedin_url": "li"})
    out = Waterfall("email", [MoltSetsStub(body), backup]).run(record)
    assert out.status is WaterfallStatus.WITHHELD
    assert backup.calls == []


def test_d_graded_lookup_falls_through_to_the_next_provider():
    backup = FakeProvider("backup", "email", (("linkedin_url",),), answers={"li": BEN})
    record = LeadRecord(record_id="lead-1", fields={"linkedin_url": "li"})
    body = ok(email=ADA, risk_score="D")
    out = Waterfall("email", [MoltSetsStub(body), backup]).run(record)
    assert (out.status, out.answered_by, out.value) == (WaterfallStatus.FOUND, "backup", BEN)


# --- validate_emails ---------------------------------------------------------------


def item(email=ADA, status="valid", sub_status=None, risk_score="A"):
    return {"email": email, "status": status, "sub_status": sub_status, "risk_score": risk_score}


def test_validation_verdicts_become_checks_matched_by_address():
    body = {"status": "ok", "results": [item(BEN, "catch-all", risk_score="C"), item()]}
    read = read_validation(body, [ADA, BEN], checked_at=NOW)
    by_email = {c.email: c for c in read.checks}
    assert by_email[ADA].result is CheckResult.VALID
    assert by_email[ADA].provider_status == "valid/risk:A"
    assert by_email[BEN].result is CheckResult.CATCH_ALL
    assert {c.checker for c in read.checks} == {"moltsets"}
    assert read.failed == {} and read.missing == []


def test_nested_results_list_is_read_too():
    body = {"status": "ok", "results": {"results": [item(sub_status="mailbox_ok")]}}
    [check] = read_validation(body, [ADA], checked_at=NOW).checks
    assert check.provider_status == "valid/mailbox_ok/risk:A"


@pytest.mark.parametrize(
    ("verdict", "expected"),
    [
        ("invalid", CheckResult.INVALID),
        ("spamtrap", CheckResult.DO_NOT_MAIL),
        ("abuse", CheckResult.DO_NOT_MAIL),
        ("do_not_mail", CheckResult.DO_NOT_MAIL),
        ("unknown", CheckResult.UNKNOWN),
    ],
)
def test_verdict_mapping(verdict, expected):
    body = {"status": "ok", "results": [item(status=verdict, risk_score="D")]}
    assert read_validation(body, [ADA], checked_at=NOW).checks[0].result is expected


def test_valid_verdict_with_a_d_grade_is_do_not_mail():
    body = {"status": "ok", "results": [item(risk_score="D")]}
    [check] = read_validation(body, [ADA], checked_at=NOW).checks
    assert check.result is CheckResult.DO_NOT_MAIL


def test_all_unknown_batch_comes_back_as_unknown_checks():
    read = read_validation({"status": "not_found", "results": []}, [ADA, BEN], checked_at=NOW)
    assert [c.result for c in read.checks] == [CheckResult.UNKNOWN, CheckResult.UNKNOWN]


def test_item_errors_are_failed_and_absent_addresses_are_missing():
    body = {"status": "ok", "results": [{"email": ADA, "error": "timeout"}]}
    read = read_validation(body, [ADA, BEN], checked_at=NOW)
    assert read.checks == [] and read.failed == {ADA: "timeout"} and read.missing == [BEN]


def test_a_verdict_for_an_address_nobody_asked_about_raises():
    body = {"status": "ok", "results": [item("eve@northwind.example")]}
    with pytest.raises(MoltSetsReadError, match="not asked"):
        read_validation(body, [ADA], checked_at=NOW)


def test_unknown_verdict_string_raises():
    with pytest.raises(MoltSetsReadError, match="verdict"):
        read_validation({"status": "ok", "results": [item(status="risky")]}, [ADA], checked_at=NOW)


def test_moltsets_validation_verifies_on_the_ladder_but_its_finder_grade_does_not():
    body = {"status": "ok", "results": [item()]}
    checks = read_validation(body, [ADA], checked_at=NOW).checks
    verified = assess_email(ADA, "moltsets-finder", checks, now=NOW)
    unchecked = assess_email(ADA, "moltsets-finder", [], now=NOW)
    assert verified.sendable and not unchecked.sendable
