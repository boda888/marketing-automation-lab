"""calls-sync-queues: env config and one full tick over real HTTP to a local server."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from aircall_server import FakeAircallServer
from calls import CallStore, EngagementEvent, Lead
from calls.cli import ConfigError, config_from_env, main, parse_user_map

T0 = datetime(2026, 12, 9, 9, 0, tzinfo=UTC)
P1, P2 = "+442079460001", "+442079460002"
SECRET = "tok-secret-123"


def seed(path, *leads):
    with CallStore(path) as store, store.engine() as eng:
        for i, lead in enumerate(leads):
            e = EngagementEvent(
                "instantly", f"r{i}", lead.lead_id, "reply", T0, reply_class="interested"
            )
            eng.ingest(e, lead)


def env_for(srv, db, **extra):
    env = {
        "CALLS_DB_PATH": str(db),
        "CALLS_AIRCALL_API_ID": "id",
        "CALLS_AIRCALL_API_TOKEN": SECRET,
        "CALLS_AIRCALL_USER_MAP": json.dumps({"rep-a": 101, "rep-b": 102}),
        "CALLS_AIRCALL_BASE_URL": srv.base_url if srv else "https://api.aircall.io/v1",
    }
    env.update(extra)
    return env


@pytest.fixture
def aircall():
    with FakeAircallServer() as srv:
        yield srv


def test_tick_fills_queues_writes_map_and_exits_0(aircall, tmp_path, capsys):
    db = tmp_path / "calls.db"
    seed(db, Lead("l1", P1, "rep-a"), Lead("l2", P2, "rep-b"))
    code = main(["--as-of", "2026-12-09T09:00:00Z"], env_for(aircall, db))
    out = capsys.readouterr().out
    report = json.loads(out)
    assert code == 0 and report["ok"] is True
    assert aircall.numbers(101) == [P1] and aircall.numbers(102) == [P2]
    assert sorted(report["map_written"]) == [P1, P2]
    assert SECRET not in out
    with CallStore(db) as store:
        assert store.load_phone_map().lookup_number(P2).lead_id == "l2"
    # second tick: queues already match, only reads, still ok
    aircall.seen.clear()
    assert main(["--as-of", "2026-12-09T09:05:00Z"], env_for(aircall, db)) == 0
    assert {m for m, *_ in aircall.seen} == {"GET"}


def test_failed_add_exits_1_and_commits_no_row(aircall, tmp_path, capsys):
    db = tmp_path / "calls.db"
    seed(db, Lead("l1", P1, "rep-a"))
    aircall.answer("POST", "/users/101/dialer_campaign/phone_numbers", 422, {"error": "bad"})
    code = main(["--as-of", "2026-12-09T09:00:00Z"], env_for(aircall, db))
    report = json.loads(capsys.readouterr().out)
    assert code == 1 and report["ok"] is False
    assert report["add_failed"] == [
        {"rep_id": "rep-a", "phone": P1, "status": "failed", "detail": "422 rejected"}
    ]
    assert report["map_written"] == []


def test_foreign_entry_is_review_only_and_does_not_fail_the_tick(aircall, tmp_path, capsys):
    db = tmp_path / "calls.db"
    seed(db)
    aircall.put(101, "+442079460099")
    assert main([], env_for(aircall, db)) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["needs_review"]["foreign"][0]["number"] == "+442079460099"
    assert aircall.numbers(101) == ["+442079460099"]


def test_config_error_exits_2_and_calls_nothing(aircall, tmp_path, capsys):
    env = env_for(aircall, tmp_path / "calls.db", CALLS_AIRCALL_USER_MAP="")
    assert main([], env) == 2
    err = capsys.readouterr().err
    assert "CALLS_AIRCALL_USER_MAP" in err and SECRET not in err
    assert aircall.seen == []


@pytest.mark.parametrize(
    ("raw", "fragment"),
    [
        ("[1, 2]", "non-empty JSON object"),
        ("{}", "non-empty JSON object"),
        ("{nope", "not JSON"),
        ('{"rep-a": "101"}', "positive integer"),
        ('{"rep-a": true}', "positive integer"),
        ('{"rep-a": 0}', "positive integer"),
        ('{" ": 1}', "empty rep id"),
        ('{"rep-a": 101, "rep-b": 101}', "mapped to both"),
        ('{"rep-a": 101, " rep-a": 102}', "twice"),
    ],
)
def test_user_map_rejects(raw, fragment):
    with pytest.raises(ConfigError, match=fragment):
        parse_user_map(raw)


def test_credentials_schemes():
    base = {"CALLS_AIRCALL_USER_MAP": '{"rep-a": 101}'}
    cfg = config_from_env({**base, "CALLS_AIRCALL_ACCESS_TOKEN": "oauth-x"})
    assert cfg.authorization == "Bearer oauth-x" and "oauth-x" not in repr(cfg)
    assert cfg.db_path == "calls.db" and cfg.timeout == 30.0
    with pytest.raises(ConfigError, match="not both"):
        config_from_env({**base, "CALLS_AIRCALL_ACCESS_TOKEN": "o", "CALLS_AIRCALL_API_ID": "i"})
    with pytest.raises(ConfigError, match="credentials missing"):
        config_from_env({**base, "CALLS_AIRCALL_API_ID": "i"})


@pytest.mark.parametrize(
    ("extra", "fragment"),
    [
        ({"CALLS_AIRCALL_TIMEOUT": "abc"}, "number of seconds"),
        ({"CALLS_AIRCALL_TIMEOUT": "600"}, r"\(0, 120\]"),
        ({"CALLS_AIRCALL_BASE_URL": "http://api.aircall.example/v1"}, "must be https"),
        ({"CALLS_AIRCALL_BASE_URL": "http://localhost.evil.example/v1"}, "must be https"),
    ],
)
def test_bad_timeout_and_base_url(extra, fragment):
    env = {"CALLS_AIRCALL_USER_MAP": '{"rep-a": 101}', "CALLS_AIRCALL_ACCESS_TOKEN": "o", **extra}
    with pytest.raises(ConfigError, match=fragment):
        config_from_env(env)


def test_naive_as_of_is_refused():
    with pytest.raises(SystemExit):
        main(["--as-of", "2026-12-09T09:00:00"], {})
