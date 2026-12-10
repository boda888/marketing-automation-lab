"""POST /v1/calls/queue/sync: the CLI tick behind the bearer token, for n8n 2.x."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from aircall_server import FakeAircallServer
from calls import CallStore, EngagementEvent, Lead
from calls.api import create_app
from calls.cli import SyncConfig
from calls.ticklock import TickLock
from fastapi.testclient import TestClient

T0 = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
P1, P2 = "+442079460001", "+442079460002"
TOKEN = "api-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def aircall():
    with FakeAircallServer() as srv:
        yield srv


def make(tmp_path, srv, *leads, sync=True):
    db = str(tmp_path / "calls.db")
    store = CallStore(db)
    with store.engine() as eng:
        for i, lead in enumerate(leads):
            e = EngagementEvent(
                "instantly", f"r{i}", lead.lead_id, "reply", T0, reply_class="interested"
            )
            eng.ingest(e, lead)
    cfg = SyncConfig(
        db_path=db,
        authorization="Bearer oauth-secret",
        user_ids={"rep-a": 101, "rep-b": 102},
        timeout=5,
        base_url=srv.base_url,
    )
    app = create_app(store, api_token=TOKEN, sync=cfg if sync else None)
    return TestClient(app), store


def test_tick_runs_and_reports_counts(tmp_path, aircall):
    client, store = make(tmp_path, aircall, Lead("l1", P1, "rep-a"), Lead("l2", P2, "rep-b"))
    r = client.post("/v1/calls/queue/sync", json={"as_of": "2026-12-10T09:00:00Z"}, headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and sorted(body["map_written"]) == [P1, P2]
    assert body["counts"]["added"] == 2 and body["counts"]["map_written"] == 2
    assert aircall.numbers(101) == [P1] and aircall.numbers(102) == [P2]
    assert store.load_phone_map().lookup_number(P1).lead_id == "l1"
    assert "oauth-secret" not in r.text


def test_empty_body_uses_the_server_clock_and_second_tick_only_reads(tmp_path, aircall):
    client, _ = make(tmp_path, aircall, Lead("l1", P1, "rep-a"))
    assert client.post("/v1/calls/queue/sync", headers=AUTH).json()["ok"] is True
    aircall.seen.clear()
    r = client.post("/v1/calls/queue/sync", json={}, headers=AUTH)
    assert r.status_code == 200 and r.json()["counts"]["added"] == 0
    assert {m for m, *_ in aircall.seen} == {"GET"}
    assert aircall.numbers(101) == [P1]  # never twice


def test_problem_tick_is_200_with_ok_false_and_counts_without_numbers(tmp_path, aircall):
    client, _ = make(tmp_path, aircall, Lead("l1", P1, "rep-a"))
    aircall.answer("POST", "/users/101/dialer_campaign/phone_numbers", 422, {"error": "bad"})
    r = client.post("/v1/calls/queue/sync", headers=AUTH)
    body = r.json()
    assert r.status_code == 200 and body["ok"] is False
    assert body["counts"]["add_failed"] == 1 and body["map_written"] == []
    assert P1 not in json.dumps(body["counts"])


def test_busy_lock_is_409_and_calls_nothing(tmp_path, aircall):
    client, store = make(tmp_path, aircall, Lead("l1", P1, "rep-a"))
    with TickLock(store.path):
        r = client.post("/v1/calls/queue/sync", headers=AUTH)
    assert r.status_code == 409 and "another queue-sync tick" in r.json()["detail"]
    assert aircall.seen == []
    assert client.post("/v1/calls/queue/sync", headers=AUTH).status_code == 200


def test_not_configured_is_503_and_auth_and_naive_time_are_refused(tmp_path, aircall):
    client, _ = make(tmp_path, aircall, sync=False)
    assert client.post("/v1/calls/queue/sync", headers=AUTH).status_code == 503
    client, _ = make(tmp_path, aircall)
    assert client.post("/v1/calls/queue/sync").status_code == 401
    r = client.post("/v1/calls/queue/sync", json={"as_of": "2026-12-10T09:00:00"}, headers=AUTH)
    assert r.status_code == 422
    assert aircall.seen == []


def test_memory_store_cannot_serve_the_sync_route():
    cfg = SyncConfig(":memory:", "Bearer x", {"rep-a": 1})
    with pytest.raises(ValueError, match="database file"):
        create_app(CallStore(":memory:"), api_token=TOKEN, sync=cfg)


def test_app_from_env_wires_sync_only_with_a_user_map(tmp_path, monkeypatch):
    from calls.api import app_from_env

    monkeypatch.setenv("CALLS_API_TOKEN", TOKEN)
    monkeypatch.setenv("CALLS_DB_PATH", str(tmp_path / "calls.db"))
    client = TestClient(app_from_env())
    assert client.post("/v1/calls/queue/sync", headers=AUTH).status_code == 503
    monkeypatch.setenv("CALLS_AIRCALL_USER_MAP", '{"rep-a": 101}')
    with pytest.raises(RuntimeError, match="queue sync misconfigured: Aircall credentials"):
        app_from_env()
