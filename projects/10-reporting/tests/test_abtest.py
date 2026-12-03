"""A/B significance on send cohorts; fictional .example leads only.

Reference p-values were computed once with statsmodels 0.14 `proportions_ztest` (pooled,
two-sided) and are pinned here; statsmodels is not a dependency.
"""

from datetime import UTC, datetime, timedelta

import pytest
from reporting import EventLog, ab_test, build_lead_table, two_proportion_z
from reporting.funnel import funnel

AS_OF = datetime(2026, 12, 3, tzinfo=UTC)
OLD = datetime(2026, 11, 2, 9, tzinfo=UTC)  # mature at 14 days


def arm_events(variant, n, replies, *, start=OLD, campaign="nl", prefix=None):
    prefix = prefix or variant
    raws = []
    for i in range(n):
        lead = f"{prefix.lower()}{i}@arm-{prefix.lower()}.example"
        at = start + timedelta(minutes=i)
        raws.append(
            {
                "source": "instantly",
                "event_id": f"s-{prefix}-{i}",
                "lead_key": lead,
                "kind": "sent",
                "at": at.isoformat(),
                "campaign": campaign,
                "variant": variant,
            }
        )
        if i < replies:
            raws.append(
                {
                    "source": "instantly",
                    "event_id": f"r-{prefix}-{i}",
                    "lead_key": lead,
                    "kind": "reply",
                    "at": (at + timedelta(days=2)).isoformat(),
                    "campaign": campaign,
                    "reply_kind": "human",
                }
            )
    return raws


def table(raws):
    return build_lead_table(EventLog().ingest(raws))


@pytest.mark.parametrize(
    ("x1", "n1", "x2", "n2", "z", "p"),
    [
        (30, 300, 50, 300, 2.401922307076306, 0.016309171877755026),
        (12, 410, 31, 395, 3.104231288223745, 0.0019077413262195506),
    ],
)
def test_z_and_p_match_statsmodels_reference(x1, n1, x2, n2, z, p):
    got_z, got_p = two_proportion_z(x1, n1, x2, n2)
    assert got_z == pytest.approx(z, rel=1e-12)
    assert got_p == pytest.approx(p, rel=1e-9)


def test_z_undefined_when_nobody_or_everybody_replied():
    assert two_proportion_z(0, 100, 0, 100) is None
    assert two_proportion_z(100, 100, 100, 100) is None
    assert two_proportion_z(0, 0, 1, 10) is None


def test_clear_winner_is_significant_with_named_denominator():
    t = table(arm_events("A", 300, 30) + arm_events("B", 300, 50))
    res = ab_test(t, as_of=AS_OF)
    (cmp,) = res.comparisons
    assert (cmp.control, cmp.variant, cmp.verdict) == ("A", "B", "significant")
    assert cmp.p_value == pytest.approx(0.016309171877755026)
    assert cmp.ci_low > 0 and cmp.ci_high > cmp.difference > 0
    assert "higher rate: B" in cmp.reason
    assert "sent - hard bounces" in res.denominator_label
    assert res.as_dict()["arms"][1] | {} == res.arms[1].as_dict()


def test_small_difference_is_not_a_winner():
    t = table(arm_events("A", 300, 30) + arm_events("B", 300, 36))
    (cmp,) = ab_test(t, as_of=AS_OF).comparisons
    assert cmp.verdict == "no_difference_detected"
    assert cmp.p_value > 0.05
    assert cmp.ci_low < 0 < cmp.ci_high


def test_small_arms_get_no_p_value():
    t = table(arm_events("A", 40, 2) + arm_events("B", 40, 9))
    (cmp,) = ab_test(t, as_of=AS_OF).comparisons
    assert cmp.verdict == "insufficient_sample"
    assert cmp.p_value is None and "A, B" in cmp.reason


def test_rare_events_fail_the_normal_approximation():
    t = table(arm_events("A", 200, 0) + arm_events("B", 200, 4))
    (cmp,) = ab_test(t, as_of=AS_OF, metric="reply_rate").comparisons
    assert cmp.verdict == "too_few_events"
    assert cmp.p_value is None and cmp.difference == pytest.approx(0.02)


def test_young_leads_are_excluded_per_arm_not_counted_as_non_repliers():
    young = AS_OF - timedelta(days=3)
    raws = arm_events("A", 300, 30) + arm_events("B", 300, 50)
    raws += arm_events("B", 200, 0, start=young, prefix="Bnew")
    res = ab_test(t := table(raws), as_of=AS_OF)
    b = res.arms[1]
    assert (b.numerator, b.denominator, b.immature_excluded) == (50, 300, 200)
    assert res.comparisons[0].verdict == "significant"
    # the funnel by variant still shows all 500 B leads, as an immature mix
    rows = funnel(t, as_of=AS_OF, by=("variant",), maturity_days=14).rows
    assert sum(r.counts["sent"] for r in rows if r.group["variant"] == "B") == 500


def test_bonferroni_over_many_arms_blocks_a_lucky_winner():
    # 30/300 vs 48/300: p ~= 0.0289 passes alpha 0.05 alone, but not 0.05 / 3 with four arms
    raws = arm_events("A", 300, 30) + arm_events("B", 300, 48)
    assert ab_test(table(raws), as_of=AS_OF).comparisons[0].verdict == "significant"
    raws += arm_events("C", 300, 31) + arm_events("D", 300, 29)
    res = ab_test(table(raws), as_of=AS_OF)
    assert res.adjusted_alpha == pytest.approx(0.05 / 3)
    verdicts = {c.variant: c.verdict for c in res.comparisons}
    assert verdicts == dict.fromkeys("BCD", "no_difference_detected")


def test_explicit_control_and_arm_subset():
    raws = arm_events("A", 300, 30) + arm_events("B", 300, 50) + arm_events("C", 300, 31)
    res = ab_test(table(raws), as_of=AS_OF, arms=["B", "C"], control="B")
    (cmp,) = res.comparisons
    assert (cmp.control, cmp.variant, cmp.verdict) == ("B", "C", "significant")
    assert "higher rate: B" in cmp.reason
    assert res.adjusted_alpha == 0.05


def test_non_overlapping_send_windows_are_flagged():
    later = OLD + timedelta(days=7)
    t = table(arm_events("A", 150, 15) + arm_events("B", 150, 15, start=later))
    assert any("non-overlapping" in w for w in ab_test(t, as_of=AS_OF).warnings)


def test_unknown_variant_and_pooled_campaigns_are_reported():
    raws = arm_events("A", 120, 12) + arm_events("B", 120, 12, campaign="de")
    raws.append(
        {
            "source": "smartlead",
            "event_id": "no-variant",
            "lead_key": "zed@no-variant.example",
            "kind": "sent",
            "at": OLD.isoformat(),
            "campaign": "nl",
        }
    )
    t = table(raws)
    assert t.row("zed@no-variant.example", "nl").variant == "Unknown"
    res = ab_test(t, as_of=AS_OF)
    assert res.unknown_variant == 1
    assert any("several campaigns" in w for w in res.warnings)
    with pytest.raises(ValueError, match="at least two"):
        ab_test(t, as_of=AS_OF, campaign="nl")


def test_variant_is_taken_from_the_first_send_only():
    raws = arm_events("A", 1, 0)
    raws.append(raws[0] | {"event_id": "step2", "at": "2026-11-05T09:00:00+00:00", "variant": "B"})
    assert table(raws).rows[0].variant == "A"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"metric": "label_meeting_rate"},
        {"alpha": 0},
        {"arms": ["A", "A"]},
        {"arms": ["A", "B"], "control": "Z"},
        {"min_per_arm": 0},
    ],
)
def test_bad_parameters_are_refused(kwargs):
    t = table(arm_events("A", 5, 0) + arm_events("B", 5, 0))
    with pytest.raises(ValueError):
        ab_test(t, as_of=AS_OF, **kwargs)


def test_naive_as_of_is_refused():
    with pytest.raises(ValueError, match="timezone"):
        ab_test(table([]), as_of=datetime(2026, 12, 3))
