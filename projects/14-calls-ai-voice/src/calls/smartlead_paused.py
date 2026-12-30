"""Read Smartlead's paused leads for one campaign, all pages, for `HoldPlanner.reconcile`.

Reconcile resumes a lead the vendor reports as paused when this lab's hold on it is over,
and reports a `held` hold the vendor does *not* list as paused as `missing`. Both need
the whole paused set of the campaign: a lost page would make real pauses look missing
(an alert storm, or a re-pause), and a page read as "paused" when the vendor ignored the
filter would resume leads that were never ours to touch. So `read_paused_pages` returns
the complete set or raises `IncompletePausedRead`; it never hands back part of one.

Request: `GET /campaigns/{campaign_id}/leads?status=PAUSED&offset=&limit=100` (auth and
base URL belong to the sequencer adapter, project 06). Smartlead's reference lists the
`status` filter values STARTED, INPROGRESS, COMPLETED, PAUSED, STOPPED and a page body
`{total_leads, data: [...]}` (search summary of api.smartlead.ai, 2026-12-28; the host was
unreachable, so the page itself was not opened). Each row is `{status, lead: {id, email,
…}}` as in `@smartlead/cli` 0.1.0 `CampaignLeadsSchema`; `lead.id` is the id the
pause / resume paths take. Until one real response confirms the shape:

- each row's own `status` is checked, so a filter the server ignores cannot turn
  in-progress leads into paused ones (those rows are counted in `not_paused`);
- a row with no lead id or no status makes the read incomplete (never guessed);
- pages must start at offset 0 and follow each other with no gap, `total_leads` must not
  change between pages (the set moved while it was read: read again), and the read ends
  only on a short page or once `total_leads` rows were seen.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from calls.hold import Hold, SequenceRef

PAGE_LIMIT = 100
ENDED_WITHIN = timedelta(days=30)  # an older ended hold has nothing left to resume
STATUSES = ("STARTED", "INPROGRESS", "COMPLETED", "PAUSED", "STOPPED")


class IncompletePausedRead(Exception):
    """The paused list could not be read to the end; do not reconcile against it."""


@dataclass(frozen=True)
class PausedRead:
    campaign_id: str
    paused: frozenset[SequenceRef]
    pages: int
    rows: int
    not_paused: int  # rows whose own status was not PAUSED (filter ignored?)
    total: int | None


def paused_page_request(campaign_id: str, offset: int = 0) -> dict:
    """Method / path / query for one page; the adapter adds `api_key` and the base URL."""
    if not str(campaign_id).strip():
        raise ValueError("campaign_id is required")
    if offset < 0:
        raise ValueError("offset must be >= 0")
    return {
        "method": "GET",
        "path": f"/campaigns/{campaign_id}/leads",
        "query": {"status": "PAUSED", "offset": str(offset), "limit": str(PAGE_LIMIT)},
        "body": None,
    }


def _rows(body: object, offset: int) -> tuple[list, int | None]:
    if isinstance(body, list):
        return body, None
    if not isinstance(body, Mapping):
        raise IncompletePausedRead(f"page at offset {offset}: body is {type(body).__name__}")
    rows = body.get("data")
    if not isinstance(rows, list):
        raise IncompletePausedRead(f"page at offset {offset}: no data list")
    total = body.get("total_leads")
    if total is None:
        return rows, None
    try:
        total = int(total)
    except (TypeError, ValueError):
        raise IncompletePausedRead(f"page at offset {offset}: total_leads {total!r}") from None
    if total < 0:
        raise IncompletePausedRead(f"page at offset {offset}: total_leads {total}")
    return rows, total


def _lead_id(row: object, offset: int) -> tuple[str, str]:
    lead = row.get("lead") if isinstance(row, Mapping) else None
    lead_id = lead.get("id") if isinstance(lead, Mapping) else None
    status = row.get("status") if isinstance(row, Mapping) else None
    if lead_id is None or isinstance(lead_id, bool) or not str(lead_id).strip():
        raise IncompletePausedRead(f"page at offset {offset}: a row has no lead.id")
    if not isinstance(status, str) or not status.strip():
        raise IncompletePausedRead(f"page at offset {offset}: lead {lead_id} has no status")
    return str(lead_id).strip(), status.strip().upper()


def read_paused_pages(campaign_id: str, pages: Iterable[tuple[int, object]]) -> PausedRead:
    """Turn the page bodies (each with the offset it was requested at) into the paused set.

    Raises `IncompletePausedRead` for any gap, shape surprise or moving total.
    """
    campaign_id = str(campaign_id).strip()
    if not campaign_id:
        raise ValueError("campaign_id is required")
    paused: set[SequenceRef] = set()
    expected, total, rows_seen, not_paused, count = 0, None, 0, 0, 0
    done = False
    for offset, body in sorted(pages, key=lambda p: p[0]):
        if done:
            raise IncompletePausedRead(f"page at offset {offset} after the last page")
        if offset != expected:
            raise IncompletePausedRead(f"expected the page at offset {expected}, got {offset}")
        rows, page_total = _rows(body, offset)
        if page_total is not None:
            if total is not None and page_total != total:
                raise IncompletePausedRead(
                    f"total_leads moved from {total} to {page_total} during the read"
                )
            total = page_total
        count += 1
        for row in rows:
            lead_id, status = _lead_id(row, offset)
            if status == "PAUSED":
                paused.add(SequenceRef("smartlead", campaign_id, lead_id))
            else:
                not_paused += 1
        rows_seen += len(rows)
        expected = offset + len(rows)
        done = len(rows) < PAGE_LIMIT or (total is not None and rows_seen >= total)
    if count == 0:
        raise IncompletePausedRead("no pages")
    if not done:
        raise IncompletePausedRead(f"the read stopped before the last page (offset {expected})")
    if total is not None and rows_seen != total:
        raise IncompletePausedRead(f"read {rows_seen} rows, total_leads says {total}")
    return PausedRead(campaign_id, frozenset(paused), count, rows_seen, not_paused, total)


@dataclass(frozen=True)
class CampaignToRead:
    campaign_id: str
    held: int
    released: int
    stopped: int


def campaigns_to_read(
    holds: Iterable[Hold],
    now: datetime,
    ended_within: timedelta = ENDED_WITHIN,
    vendor: str = "smartlead",
) -> list[CampaignToRead]:
    """The `vendor`'s campaigns a reconcile pass should read, from this lab's own holds.

    Taken from the holds, not from `CALLS_HOLD_CAMPAIGNS`: that list is not per vendor
    (an id there may be a lemlist campaign) and can be `*`, and a campaign dropped from
    it may still hold leads whose resume never landed. A campaign is listed while any of
    its holds for `vendor` (smartlead or lemlist) is `held`, or ended within
    `ended_within` of `now` (a resume that never reached the vendor shows up in the next
    read; after that window the campaign is no longer read). Counts are of the holds
    inside that window.
    """
    if vendor not in ("smartlead", "lemlist"):
        raise ValueError(f"no paused-lead read for vendor {vendor!r}")
    if ended_within <= timedelta(0):
        raise ValueError("ended_within must be positive")
    since = now - ended_within
    counts: dict[str, dict[str, int]] = {}
    for h in holds:
        if h.ref.vendor != vendor:
            continue
        if h.state != "held" and (h.ended_at is None or h.ended_at < since):
            continue
        row = counts.setdefault(h.ref.campaign_id, {"held": 0, "released": 0, "stopped": 0})
        row[h.state] = row.get(h.state, 0) + 1
    return [
        CampaignToRead(cid, c["held"], c["released"], c["stopped"])
        for cid, c in sorted(counts.items())
    ]
