"""A/B (A/Z) test significance on send cohorts: is variant B really better, or noise?

The usual sheet compares "reply rate" per variant on whatever has arrived so far and calls
the higher one the winner. Three ways that goes wrong, each refused here:

- **Unequal time to reply.** A variant whose leads were mailed yesterday has had no time to
  get a reply. Only leads whose first send is at least `maturity_days` before `as_of` are
  counted; younger leads are reported as `immature_excluded`, per arm.
- **Too little data.** Every arm needs `min_per_arm` leads in the denominator, and the normal
  approximation needs at least `min_expected` expected successes *and* failures per arm
  (pooled rate x n). Otherwise the verdict is `insufficient_sample` / `too_few_events` and no
  p-value is given, rather than a p-value nobody should read.
- **Many variants, one lucky one.** With k arms every non-control arm is tested against the
  control and alpha is Bonferroni-divided by k - 1 (Instantly's A/Z testing allows up to 26
  variants; testing 25 pairs at 0.05 finds a "winner" by chance most of the time).

Test: two-sided two-proportion z-test with the pooled proportion under H0 (the default of
statsmodels' `proportions_ztest`), p = erfc(|z| / sqrt 2). The difference also gets an
unpooled (Wald) confidence interval at the adjusted alpha. Arms whose send windows do not
overlap are flagged: a test between weeks also measures the week, not only the copy.

The arm of a lead is the `variant` of its first send in the campaign (Instantly webhooks
carry `step` and `variant`); a lead with no variant is `Unknown` and never joins an arm.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import NormalDist

from .funnel import _counts, _rates
from .leads import UNKNOWN, LeadRow, LeadTable

METRICS = ("reply_rate", "positive_rate", "crm_meeting_rate", "hard_bounce_rate")
VERDICTS = (
    "significant",
    "no_difference_detected",
    "insufficient_sample",
    "too_few_events",
)


@dataclass(frozen=True)
class Arm:
    variant: str
    numerator: int
    denominator: int
    first_send: datetime | None
    last_send: datetime | None
    immature_excluded: int

    @property
    def rate(self) -> float | None:
        return None if self.denominator == 0 else self.numerator / self.denominator

    def as_dict(self) -> dict:
        rate = self.rate
        return {
            "variant": self.variant,
            "rate": None if rate is None else round(rate, 4),
            "numerator": self.numerator,
            "denominator": self.denominator,
            "first_send": None if self.first_send is None else self.first_send.isoformat(),
            "last_send": None if self.last_send is None else self.last_send.isoformat(),
            "immature_excluded": self.immature_excluded,
        }


@dataclass(frozen=True)
class Comparison:
    control: str
    variant: str
    verdict: str
    difference: float | None  # variant rate - control rate
    z: float | None
    p_value: float | None
    ci_low: float | None
    ci_high: float | None
    reason: str

    def as_dict(self) -> dict:
        def r(x: float | None, nd: int = 4) -> float | None:
            return None if x is None else round(x, nd)

        return {
            "control": self.control,
            "variant": self.variant,
            "verdict": self.verdict,
            "difference": r(self.difference),
            "z": r(self.z, 3),
            "p_value": r(self.p_value, 5),
            "ci": [r(self.ci_low), r(self.ci_high)],
            "reason": self.reason,
        }


@dataclass
class ABTest:
    metric: str
    numerator_label: str
    denominator_label: str
    as_of: datetime
    maturity_days: int
    alpha: float
    adjusted_alpha: float
    arms: list[Arm]
    comparisons: list[Comparison]
    unknown_variant: int = 0
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "metric": self.metric,
            "numerator_label": self.numerator_label,
            "denominator_label": self.denominator_label,
            "as_of": self.as_of.isoformat(),
            "maturity_days": self.maturity_days,
            "test": "two-sided two-proportion z-test, pooled H0 variance; Bonferroni vs control",
            "alpha": self.alpha,
            "adjusted_alpha": round(self.adjusted_alpha, 6),
            "arms": [a.as_dict() for a in self.arms],
            "comparisons": [c.as_dict() for c in self.comparisons],
            "unknown_variant": self.unknown_variant,
            "warnings": list(self.warnings),
        }


def two_proportion_z(x1: int, n1: int, x2: int, n2: int) -> tuple[float, float] | None:
    """(z, two-sided p) for H0 p1 == p2 with the pooled proportion; None if undefined.

    z is (p2 - p1) / se, so a positive z means the second sample is higher.
    """
    if n1 <= 0 or n2 <= 0:
        return None
    pooled = (x1 + x2) / (n1 + n2)
    var = pooled * (1 - pooled) * (1 / n1 + 1 / n2)
    if var <= 0:
        return None
    z = (x2 / n2 - x1 / n1) / math.sqrt(var)
    return z, math.erfc(abs(z) / math.sqrt(2))


def wald_interval(x1: int, n1: int, x2: int, n2: int, alpha: float) -> tuple[float, float]:
    """Unpooled normal interval for p2 - p1 at confidence 1 - alpha."""
    p1, p2 = x1 / n1, x2 / n2
    se = math.sqrt(p1 * (1 - p1) / n1 + p2 * (1 - p2) / n2)
    q = NormalDist().inv_cdf(1 - alpha / 2)
    diff = p2 - p1
    return diff - q * se, diff + q * se


def _arm(variant: str, rows: list[LeadRow], immature: int, metric: str, as_of: datetime) -> Arm:
    rate = _rates(_counts(rows, as_of))[metric]
    sends = [r.first_sent_at for r in rows if r.first_sent_at is not None]
    return Arm(
        variant=variant,
        numerator=rate.numerator,
        denominator=rate.denominator,
        first_send=min(sends, default=None),
        last_send=max(sends, default=None),
        immature_excluded=immature,
    )


def _compare(
    control: Arm, other: Arm, *, alpha: float, min_per_arm: int, min_expected: float
) -> Comparison:
    def verdict(name: str, reason: str, **stats) -> Comparison:
        base = {"difference": None, "z": None, "p_value": None, "ci_low": None, "ci_high": None}
        return Comparison(control.variant, other.variant, name, reason=reason, **base | stats)

    small = [a.variant for a in (control, other) if a.denominator < min_per_arm]
    if small:
        return verdict(
            "insufficient_sample",
            f"fewer than {min_per_arm} leads in the denominator: {', '.join(small)}",
        )
    x1, n1, x2, n2 = control.numerator, control.denominator, other.numerator, other.denominator
    diff = x2 / n2 - x1 / n1
    pooled = (x1 + x2) / (n1 + n2)
    expected = min(n * p for n in (n1, n2) for p in (pooled, 1 - pooled))
    if expected < min_expected:
        return verdict(
            "too_few_events",
            f"expected successes or failures per arm {expected:.1f} < {min_expected:g}: "
            "the normal approximation does not hold",
            difference=diff,
        )
    zp = two_proportion_z(x1, n1, x2, n2)
    if zp is None:  # pragma: no cover - excluded by the expected-count check
        return verdict("too_few_events", "pooled rate is 0 or 1", difference=diff)
    z, p = zp
    low, high = wald_interval(x1, n1, x2, n2, alpha)
    stats = {"difference": diff, "z": z, "p_value": p, "ci_low": low, "ci_high": high}
    if p < alpha:
        better = other.variant if diff > 0 else control.variant
        return verdict("significant", f"p < {alpha:.4g}; higher rate: {better}", **stats)
    return verdict(
        "no_difference_detected",
        f"p >= {alpha:.4g}; keep testing or treat the arms as equal",
        **stats,
    )


def ab_test(
    table: LeadTable,
    *,
    as_of: datetime,
    metric: str = "reply_rate",
    arms: Sequence[str] | None = None,
    control: str | None = None,
    campaign: str | None = None,
    maturity_days: int = 14,
    alpha: float = 0.05,
    min_per_arm: int = 100,
    min_expected: float = 5.0,
) -> ABTest:
    """Compare copy variants on one send-cohort rate.

    `arms` limits the test to those variants (default: every known variant, sorted);
    `control` defaults to the first arm. `campaign` restricts to one campaign: variants
    with the same name in two campaigns are different copy.
    """
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    if metric not in METRICS:
        raise ValueError(f"metric must be one of {METRICS}")
    if not 0 < alpha < 1:
        raise ValueError("alpha must be between 0 and 1")
    if maturity_days < 0 or min_per_arm < 1 or min_expected < 0:
        raise ValueError("maturity_days >= 0, min_per_arm >= 1 and min_expected >= 0 required")

    cutoff = as_of - timedelta(days=maturity_days)
    mature: dict[str, list[LeadRow]] = {}
    immature: dict[str, int] = {}
    unknown = 0
    for r in table.rows:
        if campaign is not None and r.campaign != campaign:
            continue
        if r.first_sent_at is None or r.first_sent_at > as_of:
            continue
        if r.variant == UNKNOWN:
            unknown += 1
            continue
        if r.first_sent_at > cutoff:
            immature[r.variant] = immature.get(r.variant, 0) + 1
            mature.setdefault(r.variant, [])
            continue
        mature.setdefault(r.variant, []).append(r)

    names = list(arms) if arms is not None else sorted(mature)
    if len(names) < 2 or len(set(names)) != len(names):
        raise ValueError(f"need at least two distinct arms, got {names}")
    ctrl = control if control is not None else names[0]
    if ctrl not in names:
        raise ValueError(f"control {ctrl!r} is not one of the arms {names}")

    built = [_arm(v, mature.get(v, []), immature.get(v, 0), metric, as_of) for v in names]
    by_name = {a.variant: a for a in built}
    adjusted = alpha / (len(names) - 1)
    comparisons = [
        _compare(
            by_name[ctrl],
            a,
            alpha=adjusted,
            min_per_arm=min_per_arm,
            min_expected=min_expected,
        )
        for a in built
        if a.variant != ctrl
    ]

    warnings = []
    c = by_name[ctrl]
    for a in built:
        if a.variant == ctrl or None in (a.first_send, c.first_send):
            continue
        if a.first_send > c.last_send or c.first_send > a.last_send:
            warnings.append(
                f"{a.variant} and {ctrl} were sent in non-overlapping windows: the difference "
                "also measures the send dates, not only the copy"
            )
    if unknown:
        warnings.append(f"{unknown} sent leads have no variant and are in no arm")
    if campaign is None and len({r.campaign for r in table.rows if r.variant != UNKNOWN}) > 1:
        warnings.append("variants from several campaigns are pooled; pass campaign= to split")

    sample = _rates(_counts([], as_of))[metric]
    return ABTest(
        metric=metric,
        numerator_label=sample.numerator_label,
        denominator_label=sample.denominator_label,
        as_of=as_of,
        maturity_days=maturity_days,
        alpha=alpha,
        adjusted_alpha=adjusted,
        arms=built,
        comparisons=comparisons,
        unknown_variant=unknown,
        warnings=warnings,
    )
