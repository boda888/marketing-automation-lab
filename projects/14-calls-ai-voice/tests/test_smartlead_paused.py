"""Smartlead paused-leads read feeding hold reconcile: complete reads only, one campaign."""

from datetime import UTC, datetime, timedelta

import pytest
from calls import CallStore
from calls.api import create_app
from calls.hold import Hold, HoldAction, HoldPlanner, SequenceRef
from calls.smartlead_paused import (
    CampaignToRead,
    IncompletePausedRead,
    campaigns_to_read,
    paused_page_request,
    read_paused_pages,
)
from fastapi.testclient import TestClient

T0 = datetime(2026, 12, 28, 9, 0, tzinfo=UTC)
TOKEN = "s3cret-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def row(lead_id, status="PAUSED"):
    return {"status": status, "lead": {"id": lead_id, "email": f"l{lead_id}@acme.example"}}


def page(ids, total=None, status="PAUSED"):
    body = {"data": [row(i, status) for i in ids]}
    if total is not None:
        body["total_leads"] = total
    return body


def ref(lead, campaign="101"):
    return SequenceRef("smartlead", campaign, str(lead))


# -- the read -------------------------------------------------------------------------


def test_request_asks_for_paused_leads_one_page_at_a_time():
    req = paused_page_request("101", 200)
    assert req["method"] == "GET" and req["path"] == "/campaigns/101/leads"
    assert req["query"] == {"status": "PAUSED", "offset": "200", "limit": "100"}
    with pytest.raises(ValueError):
        paused_page_request(" ")
    with pytest.raises(ValueError):
        paused_page_request("101", -1)


def test_two_pages_read_to_the_end():
    first = page(range(1, 101), total=130)
    second = page(range(101, 131), total=130)
    read = read_paused_pages("101", [(100, second), (0, first)])  # order does not matter
    assert read.pages == 2 and read.rows == 130 and read.total == 130
    assert ref(1) in read.paused and ref(130) in read.paused and len(read.paused) == 130


def test_bare_list_and_empty_campaign():
    assert read_paused_pages("101", [(0, [row(7)])]).paused == {ref(7)}
    empty = read_paused_pages("101", [(0, {"total_leads": 0, "data": []})])
    assert empty.paused == frozenset() and empty.rows == 0


def test_rows_not_paused_are_counted_never_treated_as_paused():
    body = {"total_leads": 3, "data": [row(1), row(2, "INPROGRESS"), row(3, "completed")]}
    read = read_paused_pages("101", [(0, body)])
    assert read.paused == {ref(1)} and read.not_paused == 2


@pytest.mark.parametrize(
    "pages, message",
    [
        ([], "no pages"),
        ([(100, page(range(5)))], "expected the page at offset 0"),
        ([(0, page(range(100), total=250)), (200, page(range(50), total=250))], "offset 100"),
        ([(0, page(range(100), total=150))], "before the last page"),
        ([(0, page(range(100), total=150)), (100, page(range(30), total=160))], "moved"),
        ([(0, page(range(30), total=40))], "total_leads says 40"),
        ([(0, page(range(30))), (30, page(range(3)))], "after the last page"),
        ([(0, {"data": [{"status": "PAUSED", "lead": {"email": "x@acme.example"}}]})], "lead.id"),
        ([(0, {"data": [{"lead": {"id": 9}}]})], "no status"),
        ([(0, {"total_leads": 1})], "no data list"),
        ([(0, "<html>")], "body is str"),
        ([(0, {"total_leads": "many", "data": []})], "total_leads"),
    ],
)
def test_any_gap_or_surprise_makes_the_read_incomplete(pages, message):
    with pytest.raises(IncompletePausedRead, match=message):
        read_paused_pages("101", pages)


# -- store reconcile --------------------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    with CallStore(tmp_path / "calls.db") as s:
        yield s


PLANNER = HoldPlanner(lease=timedelta(days=2))


def seed(store, *holds, pending=()):
    with store.holds() as book:
        for h in holds:
            book.holds[h.ref] = h
        for r in pending:
            book.apply(None, HoldAction("resume", r, "outcome_no_answer", 0), "t-p", T0)


def hold(lead, state="held", campaign="101", expires=T0 + timedelta(days=2), task="t-1"):
    return Hold(task, ref(lead, campaign), T0 - timedelta(hours=1), expires, state)


def test_reconcile_scopes_to_one_campaign_and_skips_in_flight(store):
    seed(
        store,
        hold(1, "released"),  # resume never reached the vendor
        hold(2, expires=T0 - timedelta(minutes=1)),  # lease nobody expired
        hold(3),  # held, still listed as paused: fine
        hold(4),  # held, vendor does not list it: missing
        hold(5, "released"),  # resume already pending in the outbox
        hold(6, campaign="202"),  # other campaign: not part of this read
        pending=[ref(5)],
    )
    paused = {ref(1), ref(2), ref(3), ref(5), ref(9), ref(1, "202")}
    result, in_flight, queued = store.reconcile_holds(PLANNER, "smartlead", "101", paused, T0)
    assert [(a.ref.lead_id, a.reason) for a in result.resume] == [
        ("1", "resume_not_applied"),
        ("2", "lease_expired"),
    ]
    assert result.foreign == (ref(9),)
    assert [h.ref.lead_id for h in result.missing] == ["4"]
    assert in_flight == [ref(5)] and queued == []
    assert len(store.hold_outbox()) == 1  # report only: nothing written


def test_apply_queues_resumes_and_releases_the_expired_hold(store):
    seed(store, hold(1, "released"), hold(2, expires=T0 - timedelta(minutes=1)))
    _, _, queued = store.reconcile_holds(
        PLANNER, "smartlead", "101", {ref(1), ref(2)}, T0, apply=True
    )
    assert [(q.ref.lead_id, q.request["path"]) for q in queued] == [
        ("1", "/campaigns/101/leads/1/resume"),
        ("2", "/campaigns/101/leads/2/resume"),
    ]
    assert all(q.id is not None for q in queued)
    book = store.load_holds()
    assert book.get(ref(2)).state == "released" and book.get(ref(2)).end_reason == "lease_expired"
    # A second pass finds both resumes pending and queues nothing more.
    result, in_flight, again = store.reconcile_holds(
        PLANNER, "smartlead", "101", {ref(1), ref(2)}, T0, apply=True
    )
    assert result.resume == () and again == [] and in_flight == [ref(1), ref(2)]


def test_a_pause_still_in_the_outbox_is_not_missing(store):
    with store.holds() as book:
        h, action = PLANNER.on_task_open("t-1", ref(4), T0)
        book.apply(h, action, "t-1", T0)
    result, in_flight, _ = store.reconcile_holds(PLANNER, "smartlead", "101", set(), T0)
    assert result.missing == () and in_flight == [ref(4)]


# -- route ---------------------------------------------------------------------------------


@pytest.fixture
def client(store):
    return TestClient(create_app(store, api_token=TOKEN, hold_planner=PLANNER))


def test_route_reports_then_applies(client, store):
    seed(store, hold(1, "released"), hold(4))
    body = {
        "campaign_id": "101",
        "pages": [{"offset": 0, "body": page([1, 9], total=2)}],
        "as_of": T0.isoformat(),
    }
    r = client.post("/v1/calls/holds/reconcile/smartlead", json=body, headers=AUTH)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["applied"] is False and out["queued"] == []
    assert out["read"] == {"pages": 1, "rows": 2, "paused": 2, "not_paused": 0, "total_leads": 2}
    assert out["resume"] == [{"lead_id": "1", "reason": "resume_not_applied"}]
    assert out["foreign"] == ["9"] and [m["lead_id"] for m in out["missing"]] == ["4"]
    r = client.post(
        "/v1/calls/holds/reconcile/smartlead", json={**body, "apply": True}, headers=AUTH
    )
    [q] = r.json()["queued"]
    assert q["request"]["path"] == "/campaigns/101/leads/1/resume"


def test_route_refuses_an_incomplete_read_and_writes_nothing(client, store):
    seed(store, hold(1, "released"))
    body = {
        "campaign_id": "101",
        "pages": [{"offset": 0, "body": page(range(1, 101), total=150)}],
        "apply": True,
    }
    r = client.post("/v1/calls/holds/reconcile/smartlead", json=body, headers=AUTH)
    assert r.status_code == 422 and "incomplete paused read" in r.json()["detail"]
    assert store.hold_outbox() == []


def test_route_needs_auth_and_holds_configured(store):
    bare = TestClient(create_app(store, api_token=TOKEN))
    body = {"campaign_id": "101", "pages": [{"offset": 0, "body": []}]}
    assert bare.post("/v1/calls/holds/reconcile/smartlead", json=body).status_code == 401
    r = bare.post("/v1/calls/holds/reconcile/smartlead", json=body, headers=AUTH)
    assert r.status_code == 503


# -- which campaigns to read --------------------------------------------------------------


def ended(lead, state, campaign, at, vendor="smartlead"):
    r = SequenceRef(vendor, campaign, str(lead))
    return Hold("t-1", r, at - timedelta(days=1), at + timedelta(days=1), state, at, "x")


def test_campaigns_come_from_smartlead_holds_still_open_or_recently_ended():
    holds = [
        hold(1),  # held in 101
        ended(2, "released", "101", T0 - timedelta(days=3)),
        ended(3, "stopped", "202", T0 - timedelta(days=29)),  # inside the 30-day window
        ended(4, "released", "303", T0 - timedelta(days=31)),  # too old: not read
        Hold("t-2", SequenceRef("lemlist", "404", "5"), T0, T0 + timedelta(days=2)),
    ]
    todo = campaigns_to_read(holds, T0)
    assert todo == [CampaignToRead("101", 1, 1, 0), CampaignToRead("202", 0, 0, 1)]
    assert [c.campaign_id for c in campaigns_to_read(holds, T0, timedelta(days=5))] == ["101"]
    old_held = Hold("t-3", ref(6, "505"), T0 - timedelta(days=90), T0 - timedelta(days=88))
    assert [c.campaign_id for c in campaigns_to_read([old_held], T0)] == ["505"]  # lapsed
    with pytest.raises(ValueError):
        campaigns_to_read(holds, T0, timedelta(0))


def test_campaigns_route_lists_each_with_its_first_page_request(client, store):
    now = datetime.now(UTC)
    seed(store, hold(1), hold(2, "released", campaign="202"))
    with store.holds() as book:  # ended long ago: no longer read
        h = ended(3, "released", "303", now - timedelta(days=40))
        book.holds[h.ref] = h
    r = client.get("/v1/calls/holds/reconcile/smartlead/campaigns", headers=AUTH)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["vendor"] == "smartlead" and out["page_limit"] == 100 and out["count"] == 1
    [row] = out["campaigns"]
    assert row["campaign_id"] == "101" and row["holds"] == {"held": 1, "released": 0, "stopped": 0}
    assert row["request"] == paused_page_request("101")
    # 202's hold has no ended_at (seeded as released without one): never counts as recent
    r = client.get(
        "/v1/calls/holds/reconcile/smartlead/campaigns?ended_within_days=60", headers=AUTH
    )
    assert [c["campaign_id"] for c in r.json()["campaigns"]] == ["101", "303"]
    bad = "/v1/calls/holds/reconcile/smartlead/campaigns?ended_within_days=0"
    assert client.get(bad, headers=AUTH).status_code == 422


def test_campaigns_route_needs_auth_and_holds_configured(store):
    bare = TestClient(create_app(store, api_token=TOKEN))
    url = "/v1/calls/holds/reconcile/smartlead/campaigns"
    assert bare.get(url).status_code == 401
    assert bare.get(url, headers=AUTH).status_code == 503
