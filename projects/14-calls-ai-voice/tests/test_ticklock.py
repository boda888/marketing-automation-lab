"""Tick lock: a second tick on the same database is refused at once, across processes."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap

import pytest
from calls.cli import main
from calls.ticklock import TickBusy, TickLock, lock_path


def test_second_holder_is_refused_until_the_first_releases(tmp_path):
    db = str(tmp_path / "calls.db")
    first = TickLock(db)
    with first:
        with pytest.raises(TickBusy, match="another queue-sync tick"):
            TickLock(db).acquire()
        with pytest.raises(TickBusy):
            first.acquire()  # not re-entrant
    with TickLock(db):  # released on exit
        pass
    assert lock_path(db).name == "calls.db.sync-lock"


def test_lock_is_released_when_the_block_raises(tmp_path):
    db = str(tmp_path / "calls.db")
    with pytest.raises(KeyError), TickLock(db):
        raise KeyError("boom")
    with TickLock(db):
        pass


def test_other_databases_do_not_share_the_lock(tmp_path):
    with TickLock(str(tmp_path / "a.db")), TickLock(str(tmp_path / "b.db")):
        pass


def test_memory_database_has_no_lock():
    with pytest.raises(ValueError, match="database file"):
        TickLock(":memory:")


def hold_in_child(db):
    """A child process that takes the lock and waits for a line on stdin."""
    code = textwrap.dedent(
        f"""
        import sys
        from calls.ticklock import TickLock
        with TickLock({db!r}):
            print("held", flush=True)
            sys.stdin.readline()
        """
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    assert child.stdout.readline().strip() == "held"
    return child


def test_lock_held_by_another_process_and_freed_when_it_exits(tmp_path):
    db = str(tmp_path / "calls.db")
    child = hold_in_child(db)
    try:
        with pytest.raises(TickBusy):
            TickLock(db).acquire()
    finally:
        child.communicate("\n", timeout=10)
    with TickLock(db):
        pass


def test_killed_holder_leaves_no_stale_lock(tmp_path):
    db = str(tmp_path / "calls.db")
    child = hold_in_child(db)
    child.kill()
    child.wait(timeout=10)
    with TickLock(db):
        pass


def test_cli_exits_3_and_calls_nothing_while_another_tick_runs(tmp_path, capsys):
    db = tmp_path / "calls.db"
    env = {
        "CALLS_DB_PATH": str(db),
        "CALLS_AIRCALL_ACCESS_TOKEN": "oauth-secret",
        "CALLS_AIRCALL_USER_MAP": '{"rep-a": 101}',
    }

    def explode(call):  # any HTTP call would be a bug: the tick must not start
        raise AssertionError(f"called {call.method} {call.url}")

    with TickLock(str(db)):
        assert main([], env, transport=type("T", (), {"send": staticmethod(explode)})()) == 3
    err = json.loads(capsys.readouterr().err)
    assert err["skipped"] == "busy" and err["ok"] is False
    assert "oauth-secret" not in json.dumps(err)
