from datetime import UTC, datetime, timedelta

import pytest
from sequencer import SenderAccount, SequencerLead, assign_senders
from sequencer.invites import (
    InviteError,
    InviteErrorVerdict,
    InviteLedger,
    InvitePolicy,
    InviteRecord,
    InviteStatus,
    invite_error_code,
)

NOW = datetime(2026, 11, 17, 9, 0, tzinfo=UTC)
COOLDOWN = InvitePolicy(week_starts=None)  # full for limit_cooldown_days, no week boundary
ANA = "https://www.linkedin.com/in/ana-lopez-example"
BEN = "https://www.linkedin.com/in/ben-okafor-example"
CAL = "https://www.linkedin.com/in/cal-nguyen-example"


def sent(sender, url, days_ago, **kw):
    return InviteRecord(sender, url, NOW - timedelta(days=days_ago), **kw)


def lead(i, url):
    return SequencerLead(lead_id=f"l{i}", email=None, linkedin_url=url)


def test_rolling_window_counts_withdrawn_sends_and_drops_old_ones():
    ledger = InviteLedger(
        [
            sent(1, ANA, 1),
            sent(1, BEN, 6.9),
            sent(
                1,
                CAL,
                3,
                status=InviteStatus.WITHDRAWN,
                withdrawn_at=NOW - timedelta(days=1),
            ),
            sent(1, "linkedin.com/in/dee-example/", 7.5),  # outside the 7-day window
            sent(2, ANA, 0.5),
        ]
    )
    assert ledger.sent_in_window(1, NOW) == 3  # the withdrawal did not refund the send
    assert ledger.sent_in_window(2, NOW) == 1
    # Monday is not special: a send ages out exactly window_days after it went out.
    assert ledger.sent_in_window(1, NOW + timedelta(days=0.2)) == 2


def test_apply_sets_usage_and_a_limit_error_fills_the_sender_for_the_cooldown():
    senders = [SenderAccount(1, "Ava", 100), SenderAccount(2, "Bo", 100, used_this_week=99)]
    ledger = InviteLedger(
        [sent(1, ANA, 2), sent(2, BEN, 2)],
        limit_errors={1: NOW - timedelta(days=2)},
        policy=COOLDOWN,
    )
    applied = ledger.apply(senders, NOW)
    assert [s.remaining for s in applied] == [0, 99]  # stale manual counter replaced
    assert ledger.full_until(1, NOW) == NOW + timedelta(days=5)
    later = ledger.apply(senders, NOW + timedelta(days=5, minutes=1))
    assert later[0].remaining == 100 - 0  # both sends have aged out by then
    # The held lead waits for its sender instead of failing or moving to another one.
    out = assign_senders([lead(1, CAL)], applied, owners={"l1": 1})
    assert [h.reason.value for h in out.held] == ["owner_over_budget"]


def test_later_limit_error_wins_and_naive_times_are_refused():
    ledger = InviteLedger(policy=COOLDOWN)
    ledger.record_limit_error(1, NOW)
    ledger.record_limit_error(1, NOW - timedelta(days=3))
    assert ledger.full_until(1, NOW) == NOW + timedelta(days=7)
    # Default policy: full until the next Monday 00:00 UTC (NOW is Tuesday 2026-11-17).
    weekly = InviteLedger(limit_errors={1: NOW})
    assert weekly.full_until(1, NOW) == datetime(2026, 11, 23, tzinfo=UTC)
    with pytest.raises(ValueError):
        ledger.record_limit_error(1, datetime(2026, 11, 17, 9, 0))
    with pytest.raises(ValueError):
        InviteRecord(1, ANA, datetime(2026, 11, 1))
    with pytest.raises(ValueError):
        ledger.sent_in_window(1, datetime(2026, 11, 17))


def test_sweep_plans_stale_pending_only_oldest_first_and_flags_missing_ids():
    ledger = InviteLedger(
        [
            sent(1, ANA, 25, invite_id="inv-a"),
            sent(2, BEN, 30, invite_id="inv-b"),
            sent(1, CAL, 22),  # stale but no vendor id: cannot be cancelled
            sent(1, "https://www.linkedin.com/in/dee-example", 5, invite_id="inv-d"),
            sent(1, "https://www.linkedin.com/in/eve-example", 40, status=InviteStatus.ACCEPTED),
        ]
    )
    plan = ledger.plan_sweep(NOW)
    assert [(w.record.invite_id, w.age_days) for w in plan.withdraw] == [
        ("inv-b", 30),
        ("inv-a", 25),
    ]
    assert [r.profile_url for r in plan.no_invite_id] == [CAL]
    assert plan.blocked_until == {BEN: NOW + timedelta(days=21), ANA: NOW + timedelta(days=21)}
    assert [r.status for r in ledger.records].count(InviteStatus.PENDING) == 4  # planning only


def test_withdrawal_blocks_reinvite_then_expires():
    ledger = InviteLedger([sent(1, ANA, 25, invite_id="inv-a")])
    assert ledger.reinvite_blocked_until(ANA, NOW) is not None  # pending: never re-invite
    ledger.withdrawn("inv-a", NOW)
    assert ledger.reinvite_blocked_until("http://linkedin.com/in/Ana-Lopez-Example/", NOW) == (
        NOW + timedelta(days=21)
    )
    assert ledger.blocked_profiles(NOW) == {ANA}
    assert ledger.reinvite_blocked_until(ANA, NOW + timedelta(days=21, seconds=1)) is None
    assert ledger.blocked_profiles(NOW + timedelta(days=22)) == set()
    with pytest.raises(ValueError):
        ledger.withdrawn("inv-a", NOW)  # already withdrawn
    with pytest.raises(KeyError):
        ledger.withdrawn("inv-zzz", NOW)


def test_blocked_profiles_feed_assign_senders_as_held():
    ledger = InviteLedger([sent(1, ANA, 2), sent(1, BEN, 30, invite_id="inv-b")])
    ledger.withdrawn("inv-b", NOW - timedelta(days=1))
    senders = ledger.apply([SenderAccount(1, "Ava", 50)], NOW)
    out = assign_senders(
        [lead(1, ANA), lead(2, BEN), lead(3, CAL)],
        senders,
        in_campaign=ledger.blocked_profiles(NOW),
    )
    assert [p.lead.lead_id for p in out.pairs] == ["l3"]
    assert sorted(h.lead.lead_id for h in out.held) == ["l1", "l2"]


def test_records_and_policy_are_validated():
    with pytest.raises(ValueError):
        InviteLedger([InviteRecord(1, "https://www.linkedin.com/company/acme-example", NOW)])
    with pytest.raises(ValueError):
        InviteRecord(1, ANA, NOW, status=InviteStatus.WITHDRAWN)  # no withdrawn_at
    with pytest.raises(ValueError):
        InvitePolicy(window_days=0)
    custom = InviteLedger(
        [sent(1, ANA, 10, invite_id="x")], policy=InvitePolicy(stale_after_days=7)
    )
    assert [w.record.invite_id for w in custom.plan_sweep(NOW).withdraw] == ["x"]


DEE = "https://www.linkedin.com/in/dee-example"
EVE = "https://www.linkedin.com/in/eve-example"


def err(sender, url, hours_ago, code="errors/cannot_resend_yet", **kw):
    return InviteError(sender, url, code, NOW - timedelta(hours=hours_ago), **kw)


def test_one_cannot_resend_yet_blocks_the_profile_not_the_sender():
    ledger = InviteLedger()
    verdict = ledger.record_invite_error(err(1, "linkedin.com/in/Ana-Lopez-Example/", 1))
    assert verdict is InviteErrorVerdict.PROFILE_BLOCKED
    assert ledger.full_until(1, NOW) is None  # the R5 failure: a healthy sender paused
    assert ledger.apply([SenderAccount(1, "Ava", 100)], NOW)[0].remaining == 100
    assert ledger.reinvite_blocked_until(ANA, NOW) == NOW - timedelta(hours=1) + timedelta(21)
    assert ledger.blocked_profiles(NOW) == {ANA}
    assert ledger.blocked_profiles(NOW + timedelta(days=21)) == set()
    assert ledger.errors[0].code == "cannot_resend_yet"  # stored normalised, rebuildable
    again = InviteLedger(errors=ledger.errors)
    assert again.blocked_profiles(NOW) == {ANA}


def test_noted_invite_is_retried_bare_once_before_anything_is_judged():
    ledger = InviteLedger()
    for code in ("cannot_resend_yet", "errors/too_many_characters"):
        verdict = ledger.record_invite_error(err(1, ANA, 1, code, had_note=True))
        assert verdict is InviteErrorVerdict.RETRY_BARE
    assert ledger.blocked_profiles(NOW) == set()  # a note quota is no reason to block
    bare = ledger.record_invite_error(err(1, ANA, 0.5))
    assert bare is InviteErrorVerdict.PROFILE_BLOCKED


def test_429_on_a_connect_fills_the_sender_until_monday():
    ledger = InviteLedger()
    v = ledger.record_invite_error(err(1, ANA, 2, "errors/too_many_requests", had_note=True))
    assert v is InviteErrorVerdict.SENDER_FULL
    limit = ledger.sender_limit(1, NOW)
    assert limit is not None and limit.reason == "too_many_requests"
    assert limit.until == datetime(2026, 11, 23, tzinfo=UTC)
    assert ledger.blocked_profiles(NOW) == set()  # never about the recipient
    assert ledger.full_until(1, datetime(2026, 11, 23, tzinfo=UTC)) is None
    assert ledger.full_until(2, NOW) is None


def test_three_distinct_blocked_profiles_in_24h_fill_the_sender_with_evidence():
    ledger = InviteLedger()
    assert ledger.record_invite_error(err(1, ANA, 20)) is InviteErrorVerdict.PROFILE_BLOCKED
    assert ledger.record_invite_error(err(1, ANA, 10)) is InviteErrorVerdict.PROFILE_BLOCKED
    assert ledger.record_invite_error(err(1, BEN, 5)) is InviteErrorVerdict.PROFILE_BLOCKED
    assert ledger.full_until(1, NOW) is None  # same profile twice counts once
    assert ledger.record_invite_error(err(1, CAL, 1)) is InviteErrorVerdict.SENDER_FULL
    limit = ledger.sender_limit(1, NOW)
    assert limit is not None and limit.reason == "distinct_blocks"
    assert limit.evidence == (ANA, BEN, CAL)
    assert ledger.apply([SenderAccount(1, "Ava", 100)], NOW)[0].remaining == 0
    # Before the third error the sender was not full yet.
    assert ledger.full_until(1, NOW - timedelta(hours=2)) is None


def test_a_success_in_between_or_an_old_block_breaks_the_tally():
    ledger = InviteLedger([sent(1, DEE, 6 / 24)])  # a successful send 6 h ago
    ledger.record_invite_error(err(1, ANA, 8))
    ledger.record_invite_error(err(1, BEN, 4))
    assert ledger.record_invite_error(err(1, CAL, 2)) is InviteErrorVerdict.PROFILE_BLOCKED
    old = InviteLedger()
    old.record_invite_error(err(1, ANA, 30))  # outside the 24 h window
    old.record_invite_error(err(1, BEN, 4))
    assert old.record_invite_error(err(1, CAL, 2)) is InviteErrorVerdict.PROFILE_BLOCKED
    other = InviteLedger()  # blocks spread over two senders are not one sender's limit
    other.record_invite_error(err(1, ANA, 3))
    other.record_invite_error(err(2, BEN, 2))
    assert other.record_invite_error(err(1, CAL, 1)) is InviteErrorVerdict.PROFILE_BLOCKED
    noted = InviteLedger()  # noted refusals are retried bare, not counted
    for url in (ANA, BEN, CAL, EVE):
        noted.record_invite_error(err(1, url, 1, had_note=True))
    assert noted.full_until(1, NOW) is None


def test_unknown_codes_and_bad_inputs():
    ledger = InviteLedger()
    assert ledger.record_invite_error(err(1, ANA, 1, "errors/whatever")) is (
        InviteErrorVerdict.UNMAPPED
    )
    assert ledger.blocked_profiles(NOW) == set() and ledger.full_until(1, NOW) is None
    assert invite_error_code(" Errors/Already_Invited_Recently ") == "already_invited_recently"
    assert invite_error_code(None) == ""
    with pytest.raises(ValueError):
        ledger.record_invite_error(err(1, "https://www.linkedin.com/company/x-example", 1))
    with pytest.raises(ValueError):
        InviteError(1, ANA, "cannot_resend_yet", datetime(2026, 11, 17))
    with pytest.raises(ValueError):
        InvitePolicy(week_starts=7)
    with pytest.raises(ValueError):
        InvitePolicy(distinct_block_threshold=1)
    sunday = InvitePolicy(week_starts=6)
    assert sunday.full_until(NOW) == datetime(2026, 11, 22, tzinfo=UTC)
    monday = datetime(2026, 11, 23, 0, 0, tzinfo=UTC)
    assert InvitePolicy().full_until(monday) == datetime(2026, 11, 30, tzinfo=UTC)


def test_week_start_hour_and_timezone_move_the_release():
    # Found full on Sunday 2026-11-22 20:00 UTC: UTC policy clears at Monday 00:00 UTC.
    sunday_evening = datetime(2026, 11, 22, 20, 0, tzinfo=UTC)
    assert InvitePolicy().full_until(sunday_evening) == datetime(2026, 11, 23, tzinfo=UTC)
    # HeyReach: Monday 02:00 Los Angeles = 10:00 UTC in November (PST, UTC-8).
    heyreach = InvitePolicy.heyreach()
    assert heyreach.full_until(sunday_evening) == datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    # Monday 05:00 UTC is still Sunday 21:00 in LA: released the same Monday, not a week later.
    monday_early = datetime(2026, 11, 23, 5, 0, tzinfo=UTC)
    assert InvitePolicy().full_until(monday_early) == datetime(2026, 11, 30, tzinfo=UTC)
    assert heyreach.full_until(monday_early) == datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    # Exactly at the release instant, or after it: next week.
    released = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
    assert heyreach.full_until(released) == datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
    # Summer (PDT, UTC-7): the same wall-clock hour is 09:00 UTC.
    july = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
    assert heyreach.full_until(july) == datetime(2026, 7, 20, 9, 0, tzinfo=UTC)
    # Overrides keep the rest of the HeyReach defaults; results always come back in UTC.
    assert InvitePolicy.heyreach(week_start_hour=3).full_until(sunday_evening) == datetime(
        2026, 11, 23, 11, 0, tzinfo=UTC
    )
    assert heyreach.full_until(sunday_evening).tzinfo is UTC
    with pytest.raises(ValueError):
        InvitePolicy(week_start_hour=24)
    with pytest.raises(ValueError):
        InvitePolicy(week_timezone="Mars/Olympus_Mons")


def test_ledger_holds_a_heyreach_sender_until_its_pacific_reset():
    sunday_evening = datetime(2026, 11, 22, 20, 0, tzinfo=UTC)
    ledger = InviteLedger(policy=InvitePolicy.heyreach())
    ledger.record_limit_error(1, sunday_evening)
    assert ledger.full_until(1, datetime(2026, 11, 23, 9, 59, tzinfo=UTC)) is not None
    assert ledger.full_until(1, datetime(2026, 11, 23, 10, 0, tzinfo=UTC)) is None
    sender = SenderAccount(account_id=1, name="s1", weekly_invite_budget=100)
    held = ledger.apply([sender], datetime(2026, 11, 23, 9, 0, tzinfo=UTC))[0]
    assert held.used_this_week == 100
