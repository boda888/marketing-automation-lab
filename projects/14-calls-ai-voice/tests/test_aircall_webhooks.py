"""Aircall webhook health check: read, judge, re-enable with the configured events."""

from __future__ import annotations

import json

import pytest
from calls import CallStore
from calls.aircall import AircallQueueClient, HttpResponse, TransportError
from calls.aircall_webhooks import (
    ExpectedWebhook,
    check_webhooks,
    parse_webhook,
    read_webhooks,
)
from calls.api import app_from_env, create_app
from calls.cli import SyncConfig
from fastapi.testclient import TestClient

BASE = "https://api.aircall.io/v1"
INTAKE = "https://calls.lab.example/v1/calls/aircall/webhook"
EVENTS = ["call.tagged", "ai_voice_agent.ended", "ai_voice_agent.summary"]
SECRET = "hook-token-abcdef0123456789"
TOKEN = "api-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def hook(wid, url=INTAKE, active=True, events=EVENTS, **extra):
    row = {
        "webhook_id": wid,
        "url": url,
        "active": active,
        "events": list(events),
        "custom_name": "lab intake",
        "token": SECRET,
        "created_at": "2026-12-01T09:00:00.000Z",
    }
    row.update(extra)
    return row


class FakeHooks:
    """`GET /webhooks` (paged by `per_page`) and `PUT /webhooks/{id}`; scripted answers."""

    def __init__(self, *rows, per_page_cap=50):
        self.rows = {r["webhook_id"]: dict(r) for r in rows}
        self.calls = []
        self.script = []  # (method, response | exception), consumed first
        self.per_page_cap = per_page_cap

    def send(self, call):
        self.calls.append((call.method, call.url, call.json))
        for i, (method, outcome) in enumerate(self.script):
            if method == call.method:
                del self.script[i]
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome
        if call.method == "GET":
            query = dict(p.split("=") for p in call.url.split("?", 1)[1].split("&"))
            page, per = int(query["page"]), min(int(query["per_page"]), self.per_page_cap)
            rows = list(self.rows.values())
            chunk = rows[(page - 1) * per : page * per]
            more = page * per < len(rows)
            nxt = f"{BASE}/webhooks?page={page + 1}&per_page={per}" if more else None
            return HttpResponse(200, {"webhooks": chunk, "meta": {"next_page_link": nxt}})
        if call.method == "PUT":
            wid = call.url.rsplit("/", 1)[1]
            row = self.rows[wid]
            row["active"] = call.json.get("active", row["active"])
            # the vendor default this module defends against: no events -> every event
            row["events"] = call.json.get("events", ["*all*"])
            return HttpResponse(200, {"webhook": dict(row)})
        raise AssertionError(call.method)

    def puts(self):
        return [c for c in self.calls if c[0] == "PUT"]


def client_for(fake, **kw):
    return AircallQueueClient(fake, "Basic x", sleep=lambda s: None, min_interval_seconds=0, **kw)


EXPECTED = ExpectedWebhook.parse(INTAKE, ",".join(EVENTS))


def test_parse_drops_the_token_and_refuses_unclear_rows():
    h = parse_webhook(hook("w1"))
    assert h.webhook_id == "w1" and h.active is True and h.events == frozenset(EVENTS)
    assert SECRET not in repr(h)
    for bad in (
        {**hook("w1"), "active": None},  # never guess "on"
        {**hook("w1"), "active": "true"},
        {**hook("w1"), "events": None},
        {**hook("w1"), "webhook_id": ""},
        {**hook("w1"), "url": None},
        "not-a-row",
    ):
        with pytest.raises(ValueError):
            parse_webhook(bad)


def test_expected_webhook_validation():
    assert ExpectedWebhook.parse(INTAKE, " call.tagged , ,ai_voice_agent.ended").events == {
        "call.tagged",
        "ai_voice_agent.ended",
    }
    with pytest.raises(ValueError):
        ExpectedWebhook.parse(INTAKE, "")
    with pytest.raises(ValueError):
        ExpectedWebhook.parse("calls.lab.example/hook", "call.tagged")


def test_read_follows_pages_on_the_same_host_and_counts_a_row_once():
    fake = FakeHooks(*(hook(f"w{i}", url=f"https://crm.example/h{i}") for i in range(5)))
    hooks, reason = read_webhooks(client_for(fake), per_page=2)
    assert reason == "" and sorted(h.webhook_id for h in hooks) == [f"w{i}" for i in range(5)]
    assert [c[1] for c in fake.calls][0] == f"{BASE}/webhooks?page=1&per_page=2"
    with pytest.raises(ValueError):
        read_webhooks(client_for(fake), per_page=51)


def test_read_refuses_foreign_next_link_missing_list_and_bad_rows():
    fake = FakeHooks()
    fake.script.append(
        (
            "GET",
            HttpResponse(200, {"webhooks": [], "meta": {"next_page_link": "https://x.example/"}}),
        )
    )
    assert read_webhooks(client_for(fake)) == (None, "next_page_link on another host")
    fake.script.append(("GET", HttpResponse(200, {"items": []})))
    assert read_webhooks(client_for(fake))[1] == "response has no 'webhooks' list"
    fake.script.append(("GET", HttpResponse(200, {"webhooks": [{**hook("w1"), "active": 1}]})))
    assert read_webhooks(client_for(fake))[1].startswith("malformed webhook")


def test_healthy_hook_is_ok_and_nothing_is_written():
    fake = FakeHooks(hook("w1"), hook("crm", url="https://crm.example/in"))
    check = check_webhooks(client_for(fake), EXPECTED, apply=True)
    out = check.as_json()
    assert out["ok"] is True and out["alert"] is False
    assert [f["kind"] for f in out["findings"]] == ["ok"]
    assert fake.puts() == []
    assert SECRET not in json.dumps(out)


def test_trailing_slash_still_matches():
    fake = FakeHooks(hook("w1", url=INTAKE + "/"))
    assert [f.kind for f in check_webhooks(client_for(fake), EXPECTED).findings] == ["ok"]


def test_disabled_hook_is_reported_not_touched_in_report_mode():
    fake = FakeHooks(hook("w1", active=False))
    out = check_webhooks(client_for(fake), EXPECTED).as_json()
    assert out["alert"] is True and out["mode"] == "report"
    assert out["findings"][0]["kind"] == "disabled" and fake.puts() == []


def test_apply_reenables_with_the_configured_events_list():
    fake = FakeHooks(hook("w1", active=False, events=["call.tagged"]))
    out = check_webhooks(client_for(fake), EXPECTED, apply=True).as_json()
    [(method, url, body)] = fake.puts()
    assert url == f"{BASE}/webhooks/w1"
    assert body == {"active": True, "events": sorted(EVENTS)}  # never a PUT without events
    assert out["findings"][0]["kind"] == "reenabled"
    assert out["alert"] is True  # 50 failed deliveries happened: a human should know why
    assert fake.rows["w1"]["active"] is True


def test_reenable_answer_that_does_not_confirm_is_not_confirmed():
    fake = FakeHooks(hook("w1", active=False))
    fake.script.append(("PUT", HttpResponse(200, {"webhook": hook("w1", active=False)})))
    f = check_webhooks(client_for(fake), EXPECTED, apply=True).findings[0]
    assert f.kind == "not_confirmed" and f.active is False
    fake = FakeHooks(hook("w1", active=False))
    fake.script.append(("PUT", HttpResponse(200, {"ok": True})))
    assert check_webhooks(client_for(fake), EXPECTED, apply=True).findings[0].kind == (
        "not_confirmed"
    )


def test_reenable_server_error_after_send_stays_disabled_with_unknown():
    fake = FakeHooks(hook("w1", active=False))
    fake.script.append(("PUT", HttpResponse(503, None)))
    f = check_webhooks(client_for(fake), EXPECTED, apply=True).findings[0]
    assert f.kind == "disabled" and "unknown" in f.detail
    assert len(fake.puts()) == 1  # a PUT is not blindly re-sent


def test_rate_limit_on_reenable_reports_not_attempted():
    fake = FakeHooks(hook("w1", active=False))
    fake.script.append(("PUT", HttpResponse(429, None, {"Retry-After": "600"})))
    check = check_webhooks(client_for(fake), EXPECTED, apply=True)
    assert check.findings[0].kind == "disabled"
    assert check.findings[0].detail == "re-enable not attempted"
    assert check.reason == "rate limited for 600 s" and check.alert


def test_events_drift_is_reported_with_names_and_never_overwritten():
    fake = FakeHooks(hook("w1", events=["call.tagged", "call.created"]))
    f = check_webhooks(client_for(fake), EXPECTED, apply=True).findings[0]
    assert f.kind == "events_drift"
    assert f.missing_events == ("ai_voice_agent.ended", "ai_voice_agent.summary")
    assert f.extra_events == ("call.created",)
    assert fake.puts() == []


def test_missing_duplicate_and_other_disabled_hooks():
    fake = FakeHooks(hook("crm", url="https://crm.example/in", active=False))
    out = check_webhooks(client_for(fake), EXPECTED, apply=True).as_json()
    assert [f["kind"] for f in out["findings"]] == ["missing"]
    assert out["other_disabled"] == ["crm"] and fake.puts() == []  # never someone else's
    fake = FakeHooks(hook("w2"), hook("w1"))
    kinds = [f.kind for f in check_webhooks(client_for(fake), EXPECTED).findings]
    assert kinds == ["duplicate", "ok", "ok"]


def test_failed_or_rate_limited_read_is_unread_never_healthy():
    fake = FakeHooks(hook("w1"))
    fake.script += [("GET", TransportError("reset"))] * 4
    check = check_webhooks(client_for(fake), EXPECTED)
    assert check.status == "unread" and check.alert and "transport" in check.reason
    fake = FakeHooks(hook("w1"))
    fake.script.append(("GET", HttpResponse(429, None, {"Retry-After": "300"})))
    check = check_webhooks(client_for(fake), EXPECTED)
    assert check.status == "unread" and check.reason == "rate limited for 300 s"


# -- route ----------------------------------------------------------------------------


def make_app(tmp_path, fake, expected=EXPECTED):
    db = str(tmp_path / "calls.db")
    cfg = SyncConfig(db_path=db, authorization="Basic secret-pair", user_ids={"rep-a": 101})
    app = create_app(
        CallStore(db), api_token=TOKEN, sync=cfg, sync_transport=fake, webhook_expected=expected
    )
    return TestClient(app)


def test_route_reports_and_applies(tmp_path):
    fake = FakeHooks(hook("w1", active=False))
    api = make_app(tmp_path, fake)
    assert api.post("/v1/calls/aircall/webhooks/check").status_code == 401
    r = api.post("/v1/calls/aircall/webhooks/check", headers=AUTH)
    assert r.status_code == 200 and r.json()["findings"][0]["kind"] == "disabled"
    assert fake.puts() == []
    r = api.post("/v1/calls/aircall/webhooks/check", json={"apply": True}, headers=AUTH)
    assert r.json()["findings"][0]["kind"] == "reenabled"
    assert SECRET not in r.text and "secret-pair" not in r.text


def test_route_is_503_when_not_configured(tmp_path):
    api = make_app(tmp_path, FakeHooks(), expected=None)
    assert api.post("/v1/calls/aircall/webhooks/check", headers=AUTH).status_code == 503


def test_create_app_needs_sync_credentials_for_the_check():
    with pytest.raises(ValueError):
        create_app(CallStore(":memory:"), api_token=TOKEN, webhook_expected=EXPECTED)


def test_app_from_env_wiring(monkeypatch, tmp_path):
    monkeypatch.setenv("CALLS_API_TOKEN", TOKEN)
    monkeypatch.setenv("CALLS_DB_PATH", str(tmp_path / "env.db"))
    monkeypatch.setenv("CALLS_AIRCALL_WEBHOOK_URL", INTAKE)
    monkeypatch.setenv("CALLS_AIRCALL_WEBHOOK_EVENTS", ",".join(EVENTS))
    with pytest.raises(RuntimeError, match="queue sync"):
        app_from_env()
    monkeypatch.setenv("CALLS_AIRCALL_USER_MAP", '{"rep-a": 101}')
    monkeypatch.setenv("CALLS_AIRCALL_API_ID", "id")
    monkeypatch.setenv("CALLS_AIRCALL_API_TOKEN", "tok")
    paths = {r.path for r in app_from_env().routes}
    assert "/v1/calls/aircall/webhooks/check" in paths
    monkeypatch.setenv("CALLS_AIRCALL_WEBHOOK_EVENTS", "")
    with pytest.raises(RuntimeError, match="misconfigured"):
        app_from_env()
