"""LinkedIn invite ledger: rolling sent counts, invite-error verdicts, stale-invite sweep.

What the lab keeps itself, because no LinkedIn tool reports it (research R5, 2026-11-17):

- **Budget counts sends, not pending.** Vendor guides agree that withdrawing an invite does
  not give the week's quota back (search summaries, not a LinkedIn document), so every send
  in the last ``window_days`` counts — withdrawn ones included. ``SenderAccount.used_this_week``
  is computed from the ledger instead of a calendar-week counter that resets on Monday.
- **One ``cannot_resend_yet`` is about the lead, not the sender** (research R5, 2026-12-21,
  open-source outreach engines' code, not LinkedIn's wording). Unipile's
  ``errors/cannot_resend_yet`` (and ``already_invited_recently``) covers three cases: the
  recipient has a pending / withdrawn invite, a free account's note quota is spent, or the
  weekly cap. One engine logged a healthy account paused for a week on a single one. So
  ``record_invite_error`` returns a verdict: a noted invite is retried once bare; a bare one
  blocks that *profile* for ``reinvite_block_days``; the *sender* is full only on a 429
  ``too_many_requests`` to a connect, or when ``distinct_block_threshold`` different profiles
  were blocked within 24 h with no successful send in between (the profiles kept as
  evidence). A full sender stays full until the next week start (one team saw the cap
  clear "the following Monday") or, with ``week_starts=None``, ``limit_cooldown_days``. The
  week start defaults to Monday 00:00 UTC; ``week_start_hour`` / ``week_timezone`` move it,
  e.g. ``InvitePolicy.heyreach()`` = Monday 02:00 America/Los_Angeles, the time HeyReach's
  own posts give for the reset that ends its Cooldown Mode (research R5 2027-01-02, search
  summaries; the help article itself says only "next Monday"). Releasing a sender before
  the vendor does costs nothing but refused connects, which then count as fresh evidence.
- **Stale invites are withdrawn for hygiene, and re-invites wait.** Pending invites older than
  ``stale_after_days`` are planned for withdrawal (Unipile v2:
  ``POST /v2/{account_id}/users/me/relation-requests/{id}/cancel``; HeyReach / Aimfox expose
  no withdraw call). A withdrawn profile is blocked for ``reinvite_block_days`` (LinkedIn
  Help as quoted by a vendor: up to three weeks — not opened). No vendor sends an event for a
  withdrawn or ignored invite, so the send time comes from this ledger, not the vendor.

Pure functions over records the caller stores; nothing here calls LinkedIn or a vendor.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .linkedin import SenderAccount
from .models import normalise_linkedin_url


class InviteStatus(StrEnum):
    PENDING = "pending"
    ACCEPTED = "accepted"  # e.g. Unipile ``relation.new``
    WITHDRAWN = "withdrawn"


@dataclass(frozen=True)
class InviteRecord:
    sender_id: int
    profile_url: str
    sent_at: datetime
    status: InviteStatus = InviteStatus.PENDING
    invite_id: str | None = None  # vendor's request id, needed to cancel
    withdrawn_at: datetime | None = None

    def __post_init__(self) -> None:
        _aware(self.sent_at, "sent_at")
        if self.withdrawn_at is not None:
            _aware(self.withdrawn_at, "withdrawn_at")
        if (self.status is InviteStatus.WITHDRAWN) != (self.withdrawn_at is not None):
            raise ValueError("withdrawn_at is set exactly when status is withdrawn")


# Unipile problem-JSON ``type`` slugs (``errors/<slug>``) seen in practitioner code (R5).
RESEND_BLOCKED_CODES = frozenset({"cannot_resend_yet", "already_invited_recently"})
RATE_LIMITED_CODE = "too_many_requests"
NOTE_REJECTED_CODES = RESEND_BLOCKED_CODES | {"too_many_characters"}


def invite_error_code(value: str | None) -> str:
    """``"errors/cannot_resend_yet"`` (problem JSON ``type``) or a bare slug -> the slug."""
    code = (value or "").strip().lower()
    return code.removeprefix("errors/")


class InviteErrorVerdict(StrEnum):
    RETRY_BARE = "retry_bare"  # noted invite refused: send it once more without the note
    PROFILE_BLOCKED = "profile_blocked"  # this profile waits reinvite_block_days
    SENDER_FULL = "sender_full"  # every connect from this sender waits
    UNMAPPED = "unmapped"  # unknown code: neither the lead nor the sender is judged


@dataclass(frozen=True)
class InviteError:
    """One refused connect (invites only: a rate-limited *message* is not recorded here)."""

    sender_id: int
    profile_url: str
    code: str
    at: datetime
    had_note: bool = False

    def __post_init__(self) -> None:
        _aware(self.at, "invite error time")


@dataclass(frozen=True)
class SenderLimit:
    sender_id: int
    since: datetime
    until: datetime
    reason: str  # "too_many_requests" | "limit_error" | "distinct_blocks"
    evidence: tuple[str, ...] = ()  # profiles blocked inside the 24 h window


@dataclass(frozen=True)
class InvitePolicy:
    window_days: int = 7
    stale_after_days: int = 21
    reinvite_block_days: int = 21
    limit_cooldown_days: int = 7
    week_starts: int | None = 0  # weekday (Monday = 0) a full sender clears; None = cooldown
    distinct_block_threshold: int = 3
    distinct_block_window_hours: int = 24
    week_start_hour: int = 0  # wall-clock hour of the release in week_timezone
    week_timezone: str = "UTC"  # IANA zone, DST followed (Monday 02:00 PT = 09:00 / 10:00 UTC)

    @classmethod
    def heyreach(cls, **overrides: object) -> InvitePolicy:
        """Week start at HeyReach's reported reset: Monday 02:00 America/Los_Angeles."""
        values: dict[str, object] = {
            "week_starts": 0,
            "week_start_hour": 2,
            "week_timezone": "America/Los_Angeles",
        }
        values.update(overrides)
        return cls(**values)  # type: ignore[arg-type]

    def __post_init__(self) -> None:
        if min(self.window_days, self.stale_after_days, self.limit_cooldown_days) < 1:
            raise ValueError("window, stale cut-off and cooldown must be >= 1 day")
        if self.reinvite_block_days < 0:
            raise ValueError("reinvite_block_days must be >= 0")
        if self.week_starts is not None and not 0 <= self.week_starts <= 6:
            raise ValueError("week_starts is a weekday 0..6 or None")
        if self.distinct_block_threshold < 2 or self.distinct_block_window_hours < 1:
            raise ValueError("distinct-block rule needs >= 2 profiles over >= 1 hour")
        if not 0 <= self.week_start_hour <= 23:
            raise ValueError("week_start_hour is 0..23")
        try:
            ZoneInfo(self.week_timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown week_timezone: {self.week_timezone!r}") from exc

    def full_until(self, at: datetime) -> datetime:
        """When a sender found full at ``at`` may try connects again."""
        if self.week_starts is None:
            return at + timedelta(days=self.limit_cooldown_days)
        zone = ZoneInfo(self.week_timezone)
        day = at.astimezone(zone).date()
        start = day + timedelta(days=(self.week_starts - day.weekday()) % 7)
        release = datetime.combine(start, time(self.week_start_hour), tzinfo=zone)
        if release <= at:  # on the week-start day itself, at or after the hour: next week
            release = datetime.combine(
                start + timedelta(days=7), time(self.week_start_hour), tzinfo=zone
            )
        return release.astimezone(UTC)


@dataclass(frozen=True)
class Withdrawal:
    record: InviteRecord
    age_days: int


@dataclass
class SweepPlan:
    withdraw: list[Withdrawal] = field(default_factory=list)
    no_invite_id: list[InviteRecord] = field(default_factory=list)  # stale, cannot cancel yet
    blocked_until: dict[str, datetime] = field(default_factory=dict)  # after the withdrawals


class InviteLedger:
    """Sends per sender and profile, refused connects, and explicit sender-limit errors."""

    def __init__(
        self,
        records: Iterable[InviteRecord] = (),
        *,
        errors: Iterable[InviteError] = (),
        limit_errors: Mapping[int, datetime] | None = None,
        policy: InvitePolicy | None = None,
    ) -> None:
        self.policy = policy or InvitePolicy()
        self.records: list[InviteRecord] = []
        for r in records:
            self.add(r)
        self.errors: list[InviteError] = []
        for e in errors:
            self.record_invite_error(e)
        self.limit_errors: dict[int, datetime] = {}
        for sender_id, at in (limit_errors or {}).items():
            self.record_limit_error(sender_id, at)

    def add(self, record: InviteRecord) -> None:
        url = normalise_linkedin_url(record.profile_url)
        if url is None:
            raise ValueError(f"not a LinkedIn profile URL: {record.profile_url!r}")
        self.records.append(replace(record, profile_url=url))

    def record_limit_error(self, sender_id: int, at: datetime) -> None:
        """A sender-wide limit known for certain (e.g. the vendor's own "weekly limit
        reached" status). Not for ``cannot_resend_yet``: use ``record_invite_error``."""
        _aware(at, "limit error time")
        prev = self.limit_errors.get(sender_id)
        self.limit_errors[sender_id] = at if prev is None else max(prev, at)

    def record_invite_error(self, error: InviteError) -> InviteErrorVerdict:
        """Store a refused connect and say what to do with it.

        Stored with its code normalised (``errors/`` prefix dropped) so the caller can
        persist ``ledger.errors`` and rebuild the ledger later; the verdict is derived."""
        url = normalise_linkedin_url(error.profile_url)
        if url is None:
            raise ValueError(f"not a LinkedIn profile URL: {error.profile_url!r}")
        error = replace(error, profile_url=url, code=invite_error_code(error.code))
        self.errors.append(error)
        if error.code == RATE_LIMITED_CODE:
            return InviteErrorVerdict.SENDER_FULL
        if error.had_note and error.code in NOTE_REJECTED_CODES:
            return InviteErrorVerdict.RETRY_BARE
        if error.code in RESEND_BLOCKED_CODES:
            if self._distinct_blocks(error.sender_id, error.at) is not None:
                return InviteErrorVerdict.SENDER_FULL
            return InviteErrorVerdict.PROFILE_BLOCKED
        return InviteErrorVerdict.UNMAPPED

    def _blocking(self, e: InviteError) -> bool:
        return e.code in RESEND_BLOCKED_CODES and not e.had_note

    def _distinct_blocks(self, sender_id: int, at: datetime) -> tuple[str, ...] | None:
        """Profiles blocked for this sender in the window ending at ``at`` and after its
        last successful send, when there are enough of them to call the sender full."""
        start = at - timedelta(hours=self.policy.distinct_block_window_hours)
        for r in self.records:
            if r.sender_id == sender_id and start < r.sent_at <= at:
                start = r.sent_at  # a success in between clears the tally
        profiles = sorted(
            {
                e.profile_url
                for e in self.errors
                if e.sender_id == sender_id and self._blocking(e) and start < e.at <= at
            }
        )
        return tuple(profiles) if len(profiles) >= self.policy.distinct_block_threshold else None

    def sender_limit(self, sender_id: int, now: datetime) -> SenderLimit | None:
        """The limit that keeps this sender full at ``now`` (latest ``until``), or None."""
        _aware(now, "now")
        found: list[SenderLimit] = []
        at = self.limit_errors.get(sender_id)
        if at is not None:
            found.append(SenderLimit(sender_id, at, self.policy.full_until(at), "limit_error"))
        for e in self.errors:
            if e.sender_id != sender_id or e.at > now:
                continue
            if e.code == RATE_LIMITED_CODE:
                until = self.policy.full_until(e.at)
                found.append(SenderLimit(sender_id, e.at, until, RATE_LIMITED_CODE))
            elif self._blocking(e) and (evidence := self._distinct_blocks(sender_id, e.at)):
                until = self.policy.full_until(e.at)
                found.append(SenderLimit(sender_id, e.at, until, "distinct_blocks", evidence))
        live = [lim for lim in found if lim.since <= now < lim.until]
        return max(live, key=lambda lim: (lim.until, lim.since)) if live else None

    # --- budget ---------------------------------------------------------------------------

    def sent_in_window(self, sender_id: int, now: datetime) -> int:
        """Every send in the last ``window_days`` (withdrawn ones too: no refund)."""
        _aware(now, "now")
        since = now - timedelta(days=self.policy.window_days)
        return sum(1 for r in self.records if r.sender_id == sender_id and since < r.sent_at <= now)

    def full_until(self, sender_id: int, now: datetime) -> datetime | None:
        limit = self.sender_limit(sender_id, now)
        return limit.until if limit else None

    def apply(self, senders: Sequence[SenderAccount], now: datetime) -> list[SenderAccount]:
        """Senders with ``used_this_week`` from the ledger; a full sender (``sender_limit``)
        is set to its whole budget (remaining 0), so ``assign_senders`` holds its leads."""
        out = []
        for s in senders:
            used = self.sent_in_window(s.account_id, now)
            if self.full_until(s.account_id, now) is not None:
                used = max(used, s.weekly_invite_budget)
            out.append(replace(s, used_this_week=used))
        return out

    # --- re-invites and the sweep ---------------------------------------------------------

    def reinvite_blocked_until(self, profile_url: str, now: datetime) -> datetime | None:
        """Until when this profile must not be invited again, or None.

        A pending invite blocks indefinitely (returned as ``datetime.max`` in ``now``'s
        timezone); an accepted one too (already a connection); a withdrawal, or a bare
        invite refused with ``cannot_resend_yet`` / ``already_invited_recently``, blocks for
        ``reinvite_block_days``."""
        _aware(now, "now")
        url = normalise_linkedin_url(profile_url)
        if url is None:
            return None
        latest: datetime | None = None
        for r in self.records:
            if r.profile_url != url:
                continue
            if r.status is not InviteStatus.WITHDRAWN:
                return datetime.max.replace(tzinfo=now.tzinfo)
            assert r.withdrawn_at is not None
            until = r.withdrawn_at + timedelta(days=self.policy.reinvite_block_days)
            if until > now and (latest is None or until > latest):
                latest = until
        block = timedelta(days=self.policy.reinvite_block_days)
        for e in self.errors:
            if e.profile_url != url or not self._blocking(e) or not e.at <= now < e.at + block:
                continue
            if latest is None or e.at + block > latest:
                latest = e.at + block
        return latest

    def blocked_profiles(self, now: datetime) -> set[str]:
        """Profile URLs to pass as ``in_campaign`` (held, never pushed) right now."""
        urls = {r.profile_url for r in self.records} | {e.profile_url for e in self.errors}
        return {u for u in urls if self.reinvite_blocked_until(u, now) is not None}

    def plan_sweep(self, now: datetime) -> SweepPlan:
        """Pending invites older than ``stale_after_days``, oldest first. Planning only:
        record the withdrawal with ``withdrawn()`` after the cancel call succeeded."""
        _aware(now, "now")
        cut = now - timedelta(days=self.policy.stale_after_days)
        plan = SweepPlan()
        stale = sorted(
            (r for r in self.records if r.status is InviteStatus.PENDING and r.sent_at <= cut),
            key=lambda r: (r.sent_at, r.sender_id, r.profile_url),
        )
        block = timedelta(days=self.policy.reinvite_block_days)
        for r in stale:
            if not r.invite_id:
                plan.no_invite_id.append(r)
                continue
            plan.withdraw.append(Withdrawal(r, (now - r.sent_at).days))
            plan.blocked_until[r.profile_url] = now + block
        return plan

    def withdrawn(self, invite_id: str, at: datetime) -> InviteRecord:
        """Mark a pending invite withdrawn (after the vendor confirmed the cancel)."""
        _aware(at, "withdrawn time")
        for i, r in enumerate(self.records):
            if r.invite_id == invite_id:
                if r.status is not InviteStatus.PENDING:
                    raise ValueError(f"invite {invite_id} is {r.status.value}, not pending")
                self.records[i] = replace(r, status=InviteStatus.WITHDRAWN, withdrawn_at=at)
                return self.records[i]
        raise KeyError(invite_id)


def _aware(value: datetime, name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
