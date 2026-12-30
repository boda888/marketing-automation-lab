"""Read lemlist's paused leads for one campaign, all pages, for `HoldPlanner.reconcile`.

Same contract as `calls.smartlead_paused`: the complete paused set of one campaign or
`IncompletePausedRead`, never part of one (a lost page makes real pauses look `missing`;
a row read as paused when the vendor ignored the filter would resume a lead that was
never ours to touch).

Request: `GET /campaigns/{campaign_id}/leads/?state=paused&offset=&limit=100` (basic auth
and base URL `api.lemlist.com/api` belong to the sequencer adapter, project 06). The shape
is from `@corsair-dev/lemlist` 0.1.0 (npm, 2026-11-20), whose request builder sends
`campaignId` in the path and `state` / `limit` (1–500) / `offset` as query, and whose
response schema is a bare array of leads `{_id, email?, isPaused?, state?, campaignId?,
…}`; `_id` (`lea_…`) is the id `/leads/pause|start/{id}` take. lemlist's docs list a
`paused` lead state; developer.lemlist.com did not resolve from the build environment
(2026-12-30), so neither page was opened and no live lemlist call was made. Until one real
response confirms it:

- each row's own `isPaused` decides, so a `state` filter the server ignores or spells
  differently cannot turn active leads into paused ones (`isPaused: false` rows are
  counted in `not_paused`); a row with no `_id` or no boolean `isPaused` makes the read
  incomplete (never guessed);
- the body must be a list (an object, a string or an HTML error page is incomplete);
- pages start at offset 0 and follow each other with no gap, the read ends only on a short
  page, and a lead id seen on two pages means the set moved under offset paging (there
  is no total to compare): read again.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from calls.hold import SequenceRef
from calls.smartlead_paused import IncompletePausedRead, PausedRead

PAGE_LIMIT = 100


def paused_page_request(campaign_id: str, offset: int = 0) -> dict:
    """Method / path / query for one page; the adapter adds basic auth and the base URL."""
    campaign_id = str(campaign_id).strip()
    if not campaign_id or "/" in campaign_id:
        raise ValueError("campaign_id is required and must not contain '/'")
    if offset < 0:
        raise ValueError("offset must be >= 0")
    return {
        "method": "GET",
        "path": f"/campaigns/{campaign_id}/leads/",
        "query": {"state": "paused", "offset": str(offset), "limit": str(PAGE_LIMIT)},
        "body": None,
    }


def _row(row: object, offset: int) -> tuple[str, bool]:
    if not isinstance(row, Mapping):
        raise IncompletePausedRead(f"page at offset {offset}: a row is not an object")
    lead_id = row.get("_id")
    if not isinstance(lead_id, str) or not lead_id.strip():
        raise IncompletePausedRead(f"page at offset {offset}: a row has no _id")
    paused = row.get("isPaused")
    if not isinstance(paused, bool):
        raise IncompletePausedRead(f"page at offset {offset}: lead {lead_id} has no isPaused")
    return lead_id.strip(), paused


def read_paused_pages(campaign_id: str, pages: Iterable[tuple[int, object]]) -> PausedRead:
    """Turn the page bodies (each with the offset it was requested at) into the paused set.

    Raises `IncompletePausedRead` for any gap, shape surprise or lead seen twice.
    """
    campaign_id = str(campaign_id).strip()
    if not campaign_id:
        raise ValueError("campaign_id is required")
    paused: set[SequenceRef] = set()
    seen: set[str] = set()
    expected, rows_seen, not_paused, count = 0, 0, 0, 0
    done = False
    for offset, body in sorted(pages, key=lambda p: p[0]):
        if done:
            raise IncompletePausedRead(f"page at offset {offset} after the last page")
        if offset != expected:
            raise IncompletePausedRead(f"expected the page at offset {expected}, got {offset}")
        if not isinstance(body, list):
            raise IncompletePausedRead(
                f"page at offset {offset}: body is {type(body).__name__}, not a list"
            )
        count += 1
        for row in body:
            lead_id, is_paused = _row(row, offset)
            if lead_id in seen:
                raise IncompletePausedRead(
                    f"lead {lead_id} seen twice: the set moved during the read"
                )
            seen.add(lead_id)
            if is_paused:
                paused.add(SequenceRef("lemlist", campaign_id, lead_id))
            else:
                not_paused += 1
        rows_seen += len(body)
        expected = offset + len(body)
        done = len(body) < PAGE_LIMIT
    if count == 0:
        raise IncompletePausedRead("no pages")
    if not done:
        raise IncompletePausedRead(f"the read stopped before the last page (offset {expected})")
    return PausedRead(campaign_id, frozenset(paused), count, rows_seen, not_paused, None)
