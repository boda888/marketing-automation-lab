"""Cost per meeting that says what it divides, or refuses.

A "cost per meeting" in a deck is usually this month's tool invoices divided by meetings
someone counted, from leads mailed who knows when. Here:

- **Every spend line has a source and a period** (`start`..`end`, inclusive local dates).
  A line without one is refused and the result has no value: an unknown cost cannot be
  left out silently, because leaving it out makes the number look better.
- A line must lie **inside or outside** the report window. A line that straddles a window
  edge (an annual licence, a monthly invoice for a weekly report) is refused rather than
  prorated by a guess; split it into the period that belongs to the window.
- **One currency.** Mixed currencies give no value; convert before, with a named rate.
- A line can carry a `campaign`. For a single-campaign report, shared lines (no campaign)
  are excluded and listed, with a warning that the figure is direct cost only.
- **Meetings are CRM meeting objects** booked by leads *first sent inside the window*
  (send cohort, counted up to `as_of`), among delivered leads. Sequencer meeting labels are
  reported beside it as information, never as the denominator.
- Zero meetings gives no value, never 0 or infinity. A window whose end + `maturity_days`
  is after `as_of` is `mature: false` — late meetings will still lower the figure.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from .funnel import _counts
from .leads import LeadTable

STATUSES = ("ok", "incomplete_spend", "mixed_currency", "no_spend", "no_meetings")


class SpendError(ValueError):
    """A spend line that cannot be used as a cost."""


@dataclass(frozen=True)
class SpendLine:
    source: str  # where the number comes from: an invoice id, a billing export, a sheet row
    item: str  # what was bought: "Smartlead plan", "Clay credits", "domains"
    amount: Decimal
    currency: str
    start: date
    end: date  # inclusive
    campaign: str | None = None

    def as_dict(self) -> dict:
        return {
            "source": self.source,
            "item": self.item,
            "amount": str(self.amount),
            "currency": self.currency,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "campaign": self.campaign,
        }


def _date(raw: Mapping[str, Any], name: str) -> date:
    value = raw.get(name)
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value.strip():
        raise SpendError(f"{name} is missing: a cost without a period cannot be attributed")
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise SpendError(f"{name} is not an ISO date: {value!r}") from exc


def parse_spend_line(raw: Mapping[str, Any]) -> SpendLine:
    """Validate one spend line dict; missing source, period or amount is refused."""
    if not isinstance(raw, Mapping):
        raise SpendError("spend line must be an object")
    source = raw.get("source")
    if not isinstance(source, str) or not source.strip():
        raise SpendError("source is missing: name the invoice, export or sheet row")
    item = raw.get("item")
    if not isinstance(item, str) or not item.strip():
        raise SpendError("item is missing")
    amount_raw = raw.get("amount")
    if isinstance(amount_raw, bool) or not isinstance(amount_raw, str | int | float | Decimal):
        raise SpendError("amount is missing or not a number")
    try:
        amount = Decimal(str(amount_raw).strip())
    except InvalidOperation as exc:
        raise SpendError(f"amount is not a number: {amount_raw!r}") from exc
    if not amount.is_finite() or amount < 0:
        raise SpendError(f"amount must be a finite number >= 0, got {amount_raw!r}")
    currency = raw.get("currency")
    if not isinstance(currency, str) or len(currency.strip()) != 3:
        raise SpendError("currency must be a three-letter code")
    start, end = _date(raw, "start"), _date(raw, "end")
    if end < start:
        raise SpendError(f"end {end} is before start {start}")
    campaign = raw.get("campaign")
    if campaign is not None and (not isinstance(campaign, str) or not campaign.strip()):
        raise SpendError("campaign must be a non-empty string or absent")
    return SpendLine(
        source=source.strip(),
        item=item.strip(),
        amount=amount,
        currency=currency.strip().upper(),
        start=start,
        end=end,
        campaign=campaign.strip() if campaign else None,
    )


@dataclass
class CostPerMeeting:
    status: str
    start: date
    end: date
    tz: str
    as_of: datetime
    mature: bool
    campaign: str | None
    currency: str | None
    spend: Decimal | None
    crm_meetings_booked: int
    crm_meetings_held: int
    label_meetings: int
    delivered: int
    included: list[SpendLine] = field(default_factory=list)
    refused: list[tuple[Any, str]] = field(default_factory=list)
    excluded: list[tuple[SpendLine, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def _per(self, n: int) -> Decimal | None:
        if self.status != "ok" or self.spend is None or n == 0:
            return None
        return (self.spend / n).quantize(Decimal("0.01"))

    @property
    def per_booked(self) -> Decimal | None:
        return self._per(self.crm_meetings_booked)

    @property
    def per_held(self) -> Decimal | None:
        return self._per(self.crm_meetings_held)

    def as_dict(self) -> dict:
        def money(x: Decimal | None) -> str | None:
            return None if x is None else str(x)

        return {
            "status": self.status,
            "window": {"start": self.start.isoformat(), "end": self.end.isoformat()},
            "tz": self.tz,
            "as_of": self.as_of.isoformat(),
            "mature": self.mature,
            "campaign": self.campaign,
            "currency": self.currency,
            "spend": money(self.spend),
            "cost_per_crm_meeting_booked": money(self.per_booked),
            "cost_per_crm_meeting_held": money(self.per_held),
            "denominator_label": (
                "CRM meetings booked by delivered leads first sent in the window, as of as_of"
            ),
            "crm_meetings_booked": self.crm_meetings_booked,
            "crm_meetings_held": self.crm_meetings_held,
            "label_meetings_info": self.label_meetings,
            "delivered": self.delivered,
            "included": [s.as_dict() for s in self.included],
            "refused": [{"line": raw, "reason": why} for raw, why in self.refused],
            "excluded": [{"line": s.as_dict(), "reason": why} for s, why in self.excluded],
            "warnings": list(self.warnings),
        }


def cost_per_meeting(
    table: LeadTable,
    spend: Iterable[Mapping[str, Any] | SpendLine],
    *,
    start: date,
    end: date,
    as_of: datetime,
    tz: str = "UTC",
    campaign: str | None = None,
    maturity_days: int = 14,
) -> CostPerMeeting:
    """Spend in [start, end] (local dates, inclusive) / CRM meetings of that send cohort."""
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    if end < start:
        raise ValueError("end is before start")
    if maturity_days < 0:
        raise ValueError("maturity_days must be >= 0")
    zone = ZoneInfo(tz)

    included: list[SpendLine] = []
    refused: list[tuple[Any, str]] = []
    excluded: list[tuple[SpendLine, str]] = []
    warnings: list[str] = []
    for raw in spend:
        try:
            line = raw if isinstance(raw, SpendLine) else parse_spend_line(raw)
        except SpendError as exc:
            refused.append((raw, str(exc)))
            continue
        if line.end < start or line.start > end:
            excluded.append((line, "outside the window"))
        elif line.start < start or line.end > end:
            refused.append(
                (
                    line.as_dict(),
                    f"period {line.start}..{line.end} straddles the window {start}..{end}; "
                    "split the line instead of prorating by a guess",
                )
            )
        elif campaign is not None and line.campaign is None:
            excluded.append((line, "shared cost, no allocation rule for one campaign"))
        elif campaign is not None and line.campaign != campaign:
            excluded.append((line, f"belongs to campaign {line.campaign}"))
        else:
            included.append(line)

    rows = [
        r
        for r in table.rows
        if r.first_sent_at is not None
        and r.first_sent_at <= as_of
        and start <= r.first_sent_at.astimezone(zone).date() <= end
        and (campaign is None or r.campaign == campaign)
    ]
    c = _counts(rows, as_of)
    currencies = sorted({s.currency for s in included})
    if refused:
        status = "incomplete_spend"
    elif len(currencies) > 1:
        status = "mixed_currency"
    elif not included:
        status = "no_spend"
    elif c["crm_meetings_booked"] == 0:
        status = "no_meetings"
    else:
        status = "ok"
    total = sum((s.amount for s in included), Decimal(0)) if len(currencies) == 1 else None

    if campaign is not None and any("shared cost" in why for _, why in excluded):
        warnings.append("shared costs excluded: this is direct campaign cost only")
    if c["label_meetings"] and c["label_meetings"] != c["crm_meetings_booked"]:
        warnings.append(
            f"sequencer labels claim {c['label_meetings']} meetings, the CRM has "
            f"{c['crm_meetings_booked']}; the CRM figure is used"
        )
    window_end = datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=zone)
    return CostPerMeeting(
        status=status,
        start=start,
        end=end,
        tz=tz,
        as_of=as_of,
        mature=window_end + timedelta(days=maturity_days) <= as_of,
        campaign=campaign,
        currency=currencies[0] if len(currencies) == 1 else None,
        spend=total,
        crm_meetings_booked=c["crm_meetings_booked"],
        crm_meetings_held=c["crm_meetings_held"],
        label_meetings=c["label_meetings"],
        delivered=c["delivered"],
        included=included,
        refused=refused,
        excluded=excluded,
        warnings=warnings,
    )
