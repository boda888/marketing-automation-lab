"""lemlist paused-leads read feeding hold reconcile: complete reads only, one campaign."""

from datetime import UTC, datetime, timedelta

import pytest
from calls import CallStore
from calls.api import create_app
from calls.hold import Hold, HoldPlanner, SequenceRef
from calls.lemlist_paused import paused_page_request, read_paused_pages
from calls.smartlead_paused import CampaignToRead, IncompletePausedRead, campaigns_to_read
from fastapi.testclient import TestClient

T0 = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)
TOKEN = "s3cret-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CAMP = "cam_A"


def row(n, paused=True):
    return {"_id": f"lea_{n}", "email": f"l{n}@acme.example", "isPaused": paused, "state": "x"}


def page(ns, paused=True):
    return [row(n, paused) for n in ns]


def ref(n, campaign=CAMP):
    return SequenceRef("lemlist", campaign, f"lea_{n}")


# -- the read -------------------------------------------------------------------------


def test_request_asks_for_paused_leads_one_page_at_a_time():
    req = paused_page_request(CAMP, 100)
    assert req["method"] == "GET" and req["path"] == "/campaigns/cam_A/leads/"
    assert req["query"] == {"state": "paused", "offset": "100", "limit": "100"}
    for bad in (" ", "cam/../x"):
        with pytest.raises(ValueError):
            paused_page_request(bad)
    with pytest.raises(ValueError):
        paused_page_request(CAMP, -1)


def test_two_pages_read_to_the_short_page():
    read = read_paused_pages(CAMP, [(100, page(range(100, 130))), (0, page(range(100)))])
    assert read.pages == 2 and read.rows == 130 and read.total is None
    assert ref(0) in read.paused and ref(129) in read.paused and len(read.paused) == 130


def test_empty_campaign_and_exact_multiple_needs_the_empty_last_page():
    assert read_paused_pages(CAMP, [(0, [])]).paused == frozenset()
    with pytest.raises(IncompletePausedRead, match="before the last page"):
        read_paused_pages(CAMP, [(0, page(range(100)))])
    full = read_paused_pages(CAMP, [(0, page(range(100))), (100, [])])
    assert len(full.paused) == 100 and full.pages == 2


def test_rows_not_paused_are_counted_never_treated_as_paused():
    read = read_paused_pages(CAMP, [(0, [row(1), row(2, False), row(3, False)])])
    assert read.paused == {ref(1)} and read.not_paused == 2


@pytest.mark.parametrize(
    "pages, message",
    [
        ([], "no pages"),
        ([(100, page(range(5)))], "expected the page at offset 0"),
        ([(0, page(range(100))), (200, page(range(5)))], "offset 100"),
        ([(0, page(range(30))), (30, page(range(30, 33)))], "after the last page"),
        ([(0, page(range(100))), (100, page(range(99, 120)))], "lea_99 seen twice"),
        ([(0, [{"email": "x@acme.example", "isPaused": True}])], "no _id"),
        ([(0, [{"_id": "lea_1", "state": "paused"}])], "no isPaused"),
        ([(0, [{"_id": "lea_1", "isPaused": "true"}])], "no isPaused"),
        ([(0, ["lea_1"])], "not an object"),
        ([(0, {"leads": []})], "body is dict"),
        ([(0, "<html>")], "body is str"),
    ],
)
def test_any_gap_or_surprise_makes_the_read_incomplete(pages, message):
    with pytest.raises(IncompletePausedRead, match=message):
        read_paused_pages(CAMP, pages)


# -- which campaigns ---------------------------------------------------------------------


def hold(n, state="held", campaign=CAMP, vendor="lemlist", ended_at=None):
    r = SequenceRef(vendor, campaign, f"lea_{n}")
    return Hold("t-1", r, T0 - timedelta(hours=1), T0 + timedelta(days=2), state, ended_at)


def test_campaigns_per_vendor():
    holds = [
        hold(1),
        hold(2, "released", "cam_B", ended_at=T0 - timedelta(days=2)),
        hold(3, "released", "cam_C", ended_at=T0 - timedelta(days=40)),  # too old
        hold(4, campaign="101", vendor="smartlead"),
    ]
    assert campaigns_to_read(holds, T0, vendor="lemlist") == [
        CampaignToRead("cam_A", 1, 0, 0),
        CampaignToRead("cam_B", 0, 1, 0),
    ]
    assert [c.campaign_id for c in campaigns_to_read(holds, T0)] == ["101"]  # default
    with pytest.raises(ValueError):
        campaigns_to_read(holds, T0, vendor="instantly")


# -- routes ------------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    with CallStore(tmp_path / "calls.db") as s:
        yield s


PLANNER = HoldPlanner(lease=timedelta(days=2))


@pytest.fixture
def client(store):
    return TestClient(create_app(store, api_token=TOKEN, hold_planner=PLANNER))


def seed(store, *holds):
    with store.holds() as book:
        for h in holds:
            book.holds[h.ref] = h


def test_route_reports_then_applies_a_lemlist_resume(client, store):
    seed(store, hold(1, "released"), hold(4), hold(5, campaign="101", vendor="smartlead"))
    body = {
        "campaign_id": CAMP,
        "pages": [{"offset": 0, "body": [row(1), row(9), row(7, False)]}],
        "as_of": T0.isoformat(),
    }
    r = client.post("/v1/calls/holds/reconcile/lemlist", json=body, headers=AUTH)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["applied"] is False and out["queued"] == []
    assert out["read"] == {"pages": 1, "rows": 3, "paused": 2, "not_paused": 1, "total_leads": None}
    assert out["resume"] == [{"lead_id": "lea_1", "reason": "resume_not_applied"}]
    assert out["foreign"] == ["lea_9"] and [m["lead_id"] for m in out["missing"]] == ["lea_4"]
    assert store.hold_outbox() == []
    r = client.post("/v1/calls/holds/reconcile/lemlist", json={**body, "apply": True}, headers=AUTH)
    [q] = r.json()["queued"]
    assert q["request"] == {
        "method": "POST",
        "path": "/leads/start/lea_1",
        "query": {"campaignId": CAMP},
        "body": None,
    }


def test_a_smartlead_body_on_the_lemlist_route_is_refused(client, store):
    seed(store, hold(1, "released"))
    body = {"campaign_id": CAMP, "pages": [{"offset": 0, "body": {"data": [], "total_leads": 0}}]}
    r = client.post("/v1/calls/holds/reconcile/lemlist", json={**body, "apply": True}, headers=AUTH)
    assert r.status_code == 422 and "incomplete paused read" in r.json()["detail"]
    assert store.hold_outbox() == []


def test_campaigns_route_lists_lemlist_only(client, store):
    seed(store, hold(1), hold(2, campaign="101", vendor="smartlead"))
    r = client.get("/v1/calls/holds/reconcile/lemlist/campaigns", headers=AUTH)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["vendor"] == "lemlist" and out["page_limit"] == 100 and out["count"] == 1
    [c] = out["campaigns"]
    assert c["campaign_id"] == CAMP and c["request"] == paused_page_request(CAMP)
    smart = client.get("/v1/calls/holds/reconcile/smartlead/campaigns", headers=AUTH).json()
    assert [c["campaign_id"] for c in smart["campaigns"]] == ["101"]


def test_lemlist_routes_need_auth_and_holds_configured(store):
    bare = TestClient(create_app(store, api_token=TOKEN))
    url = "/v1/calls/holds/reconcile/lemlist"
    body = {"campaign_id": CAMP, "pages": [{"offset": 0, "body": []}]}
    assert bare.post(url, json=body).status_code == 401
    assert bare.post(url, json=body, headers=AUTH).status_code == 503
    assert bare.get(f"{url}/campaigns").status_code == 401
    assert bare.get(f"{url}/campaigns", headers=AUTH).status_code == 503
