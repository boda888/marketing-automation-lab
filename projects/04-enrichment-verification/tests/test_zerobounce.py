"""ZeroBounce response reader: verdicts become checks, non-verdicts never do.

Shapes follow ``@zerobounce/zero-bounce-sdk`` 5.1.1 types and the vendor n8n node 1.1.7
source (R3 note 2026-12-10); they are not recorded live responses.
"""

from datetime import UTC, datetime, timedelta

import pytest
from enrichment import (
    CheckResult,
    EmailCheck,
    EmailStatus,
    ZeroBounceCallError,
    assess_email,
    read_zerobounce,
)

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
ADA = "ada@northwind.example"
BEN = "ben@northwind.example"


def result(address=ADA, status="valid", sub_status="", **extra):
    return {"address": address, "status": status, "sub_status": sub_status, **extra}


# --- single /validate ----------------------------------------------------------


def test_single_valid_result_is_one_check():
    read = read_zerobounce(result(active_in_days="30"), checked_at=NOW, email=ADA)
    [check] = read.checks
    assert (check.email, check.result, check.checker) == (ADA, CheckResult.VALID, "zerobounce")
    assert read.pending == [] and read.failed == {}


def test_single_result_keeps_sub_status_as_context():
    read = read_zerobounce(result(status="catch-all", sub_status="accept_all"), checked_at=NOW)
    assert read.checks[0].provider_status == "catch-all/accept_all"
    assert read.checks[0].result is CheckResult.CATCH_ALL


def test_greylist_message_only_body_is_pending_not_unknown():
    body = {"Message": "Greylisted. Please check back in 30 minutes."}
    read = read_zerobounce(body, checked_at=NOW, email=f" {ADA} ")
    assert read.checks == []
    assert read.pending == [ADA]


def test_greylist_body_without_the_asked_address_cannot_be_placed():
    with pytest.raises(ValueError, match="pass email="):
        read_zerobounce({"Message": "Greylisted"}, checked_at=NOW)


def test_greylisted_unknown_with_a_status_is_still_a_check():
    # Without greylist_processing a greylisted address comes back unknown: an inconclusive check.
    read = read_zerobounce(result(status="unknown", sub_status="greylisted"), checked_at=NOW)
    assert read.checks[0].result is CheckResult.UNKNOWN


def test_answer_for_another_address_raises():
    with pytest.raises(ValueError, match="not for"):
        read_zerobounce(result(address=BEN), checked_at=NOW, email=ADA)


def test_address_compare_ignores_case_and_blanks():
    read = read_zerobounce(result(address="Ada@Northwind.example"), checked_at=NOW, email=ADA)
    assert len(read.checks) == 1


@pytest.mark.parametrize(
    "body",
    [
        {"status": "valid"},
        {"address": ADA},
        {"address": "  ", "status": "valid"},
        {"address": ADA, "status": None},
        {},
    ],
)
def test_result_without_address_or_status_is_not_a_verdict(body):
    with pytest.raises(ValueError):
        read_zerobounce(body, checked_at=NOW, email=ADA)


def test_error_body_is_a_failed_call():
    with pytest.raises(ZeroBounceCallError, match="Invalid API key"):
        read_zerobounce({"error": "Invalid API key"}, checked_at=NOW, email=ADA)


def test_non_object_body_raises():
    with pytest.raises(ValueError, match="must be an object"):
        read_zerobounce("valid", checked_at=NOW)


def test_unmapped_status_still_raises():
    with pytest.raises(ValueError, match="unknown ZeroBounce status"):
        read_zerobounce(result(status="probably_ok"), checked_at=NOW)


# --- /validatebatch ------------------------------------------------------------


def test_batch_splits_results_and_per_address_errors():
    body = {
        "email_batch": [
            result(),
            result(address=BEN, status="invalid", sub_status="mailbox_not_found"),
        ],
        "errors": [{"email_address": "cy@northwind.example", "error": "Invalid email"}],
    }
    read = read_zerobounce(body, checked_at=NOW)
    assert [(c.email, c.result) for c in read.checks] == [
        (ADA, CheckResult.VALID),
        (BEN, CheckResult.INVALID),
    ]
    # The n8n node would emit this entry as an item without status; here it is never a check.
    assert read.failed == {"cy@northwind.example": "Invalid email"}


@pytest.mark.parametrize("who", ["all", "All", " ALL "])
def test_batch_error_for_all_addresses_is_a_failed_call(who):
    body = {"email_batch": [], "errors": [{"email_address": who, "error": "Out of credits"}]}
    with pytest.raises(ZeroBounceCallError, match="all addresses: Out of credits"):
        read_zerobounce(body, checked_at=NOW)


def test_batch_error_entry_without_address_raises():
    body = {"email_batch": [], "errors": [{"error": "boom"}]}
    with pytest.raises(ValueError, match="names no address"):
        read_zerobounce(body, checked_at=NOW)


def test_batch_with_an_item_missing_status_raises():
    body = {"email_batch": [result(), {"address": BEN}], "errors": []}
    with pytest.raises(ValueError, match="not a verdict"):
        read_zerobounce(body, checked_at=NOW)


def test_batch_message_only_item_raises():
    body = {"email_batch": [{"Message": "Greylisted"}], "errors": []}
    with pytest.raises(ValueError, match="names no address"):
        read_zerobounce(body, checked_at=NOW)


def test_batch_address_both_checked_and_failed_raises():
    body = {"email_batch": [result()], "errors": [{"email_address": ADA.upper(), "error": "x"}]}
    with pytest.raises(ValueError, match="both checked and failed"):
        read_zerobounce(body, checked_at=NOW)


def test_batch_lists_must_be_lists():
    with pytest.raises(ValueError, match="must be lists"):
        read_zerobounce({"email_batch": result(), "errors": []}, checked_at=NOW)


def test_empty_batch_is_empty_read():
    read = read_zerobounce({"email_batch": [], "errors": []}, checked_at=NOW)
    assert read.checks == [] and read.failed == {} and read.pending == []


# --- held sub-status ------------------------------------------------------------


def test_valid_ai_agent_mailbox_is_held_from_verified():
    check = EmailCheck.from_zerobounce(ADA, "valid", "AI_Agent_Mailbox", checked_at=NOW)
    assert check.result is CheckResult.UNKNOWN
    assert check.provider_status == "valid/ai_agent_mailbox"
    a = assess_email(ADA, "finder", [check], now=NOW + timedelta(hours=1))
    assert a.status is EmailStatus.CHECKED and not a.sendable


def test_valid_allowed_is_the_owners_filter_not_a_check():
    check = EmailCheck.from_zerobounce(ADA, "valid", "allowed", checked_at=NOW)
    assert (check.result, check.provider_status) == (CheckResult.UNKNOWN, "valid/allowed")
    a = assess_email(ADA, "finder", [check], now=NOW + timedelta(hours=1))
    assert a.status is EmailStatus.CHECKED and not a.sendable


def test_catch_all_ai_agent_mailbox_stays_catch_all():
    check = EmailCheck.from_zerobounce(ADA, "catch-all", "ai_agent_mailbox", checked_at=NOW)
    assert check.result is CheckResult.CATCH_ALL


def test_other_valid_sub_statuses_still_verify():
    check = EmailCheck.from_zerobounce(ADA, "valid", "alias_address", checked_at=NOW)
    a = assess_email(ADA, "finder", [check], now=NOW + timedelta(hours=1))
    assert a.status is EmailStatus.VERIFIED


def test_held_sub_status_does_not_soften_a_bad_status():
    check = EmailCheck.from_zerobounce(ADA, "do_not_mail", "ai_agent_mailbox", checked_at=NOW)
    assert check.result is CheckResult.DO_NOT_MAIL
