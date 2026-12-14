"""`calls-sync-queues`: one Power Dialer sync tick from the environment, for cron or n8n.

    CALLS_DB_PATH=calls.db \\
    CALLS_AIRCALL_API_ID=... CALLS_AIRCALL_API_TOKEN=... \\
    CALLS_AIRCALL_USER_MAP='{"rep-a": 101, "rep-b": 102}' \\
    calls-sync-queues            # or: python -m calls.cli

Environment:

- `CALLS_DB_PATH` — the same SQLite file the API serves (default `calls.db`);
- `CALLS_AIRCALL_API_ID` + `CALLS_AIRCALL_API_TOKEN` (Basic auth, Aircall customers) **or**
  `CALLS_AIRCALL_ACCESS_TOKEN` (OAuth, technology partners) — exactly one scheme;
- `CALLS_AIRCALL_USER_MAP` — JSON object rep id -> Aircall user id (positive integer). Two
  reps on one Aircall user is refused: both would read and rewrite the same queue, and each
  tick would delete the other rep's lab-managed numbers;
- `CALLS_AIRCALL_TIMEOUT` — seconds per connect / read (default 30);
- `CALLS_CALLING_HOURS` — e.g. `mon-fri 09:00-18:00` in each lead's local time
  (`calls.hours`): numbers are queued only inside it; leads outside it or with an unknown
  zone are reported in `held` and their lab entries removed. Unset = no gate;
- `CALLS_VOICE_REP` — the pseudo-rep whose tasks an AI voice agent rings (`calls.voice_batch`):
  no user id, never read or queued, not reported as unread;
- `CALLS_AIRCALL_BASE_URL` — only for tests against a local server (default the public API).

Prints one JSON report on stdout. Exit codes: `0` the tick did everything it planned; `1` it
ran but something needs a look (a queue not read, a call failed / unknown / not attempted,
a rate limit, a map row rejected) — the next tick replans from the live queues, so the code
is for alerting, not for retrying; `2` configuration error, nothing was called. Credentials
never appear in the report or in error messages. Exit `3`: another tick holds the lock on
this database (`calls.ticklock`), so this one read and called nothing — overlapping ticks
would both add the same number. The same tick runs behind `POST /v1/calls/queue/sync`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from calls.aircall import (
    BASE_URL,
    AircallQueueClient,
    SyncReport,
    Transport,
    basic_auth,
    sync_queues,
)
from calls.hours import CallingHours
from calls.store import CallStore
from calls.ticklock import TickBusy, TickLock
from calls.transport import UrllibTransport


class ConfigError(ValueError):
    """The environment cannot run a tick; nothing was called."""


@dataclass(frozen=True)
class SyncConfig:
    db_path: str
    authorization: str
    user_ids: dict[str, int]
    timeout: float = 30.0
    base_url: str = BASE_URL
    hours: CallingHours | None = None
    voice_rep: str | None = None  # pseudo-rep of AI-voice tasks: no queue, never queued

    def __repr__(self) -> str:  # never print the credentials
        return f"SyncConfig(db_path={self.db_path!r}, user_ids={self.user_ids!r})"


def parse_user_map(raw: str) -> dict[str, int]:
    """`{"rep": user_id}` with non-empty rep ids, positive int ids, no id shared by two reps."""
    if not raw.strip():
        raise ConfigError("CALLS_AIRCALL_USER_MAP is required (JSON rep id -> Aircall user id)")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ConfigError(f"CALLS_AIRCALL_USER_MAP is not JSON: {exc}") from None
    if not isinstance(data, dict) or not data:
        raise ConfigError("CALLS_AIRCALL_USER_MAP must be a non-empty JSON object")
    out: dict[str, int] = {}
    owner: dict[int, str] = {}
    for rep, user in data.items():
        rep = rep.strip()
        if not rep:
            raise ConfigError("CALLS_AIRCALL_USER_MAP has an empty rep id")
        if isinstance(user, bool) or not isinstance(user, int) or user <= 0:
            raise ConfigError(f"Aircall user id for {rep!r} must be a positive integer")
        if rep in out:
            raise ConfigError(f"rep {rep!r} appears twice after trimming")
        if user in owner:
            raise ConfigError(f"Aircall user {user} is mapped to both {owner[user]!r} and {rep!r}")
        owner[user] = rep
        out[rep] = user
    return out


def config_from_env(env: Mapping[str, str]) -> SyncConfig:
    def get(name: str) -> str:
        return env.get(name, "").strip()

    api_id, api_token, oauth = (
        get("CALLS_AIRCALL_API_ID"),
        get("CALLS_AIRCALL_API_TOKEN"),
        get("CALLS_AIRCALL_ACCESS_TOKEN"),
    )
    if oauth and (api_id or api_token):
        raise ConfigError("set either CALLS_AIRCALL_ACCESS_TOKEN or the API id + token, not both")
    if oauth:
        authorization = f"Bearer {oauth}"
    elif api_id and api_token:
        authorization = basic_auth(api_id, api_token)
    else:
        raise ConfigError(
            "Aircall credentials missing: CALLS_AIRCALL_API_ID + CALLS_AIRCALL_API_TOKEN "
            "or CALLS_AIRCALL_ACCESS_TOKEN"
        )
    try:
        timeout = float(get("CALLS_AIRCALL_TIMEOUT") or 30)
    except ValueError:
        raise ConfigError("CALLS_AIRCALL_TIMEOUT must be a number of seconds") from None
    if not 0 < timeout <= 120:
        raise ConfigError("CALLS_AIRCALL_TIMEOUT must be in (0, 120] seconds")
    base_url = (get("CALLS_AIRCALL_BASE_URL") or BASE_URL).rstrip("/")
    parsed = urlparse(base_url)
    local = parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
    if not (parsed.scheme == "https" and parsed.hostname) and not local:
        raise ConfigError("CALLS_AIRCALL_BASE_URL must be https (plain http only on localhost)")
    user_ids = parse_user_map(env.get("CALLS_AIRCALL_USER_MAP", ""))
    voice_rep = get("CALLS_VOICE_REP") or None
    if voice_rep in user_ids:
        raise ConfigError("CALLS_VOICE_REP must not have an Aircall user id (it has no queue)")
    hours = None
    if get("CALLS_CALLING_HOURS"):
        try:
            hours = CallingHours.parse(get("CALLS_CALLING_HOURS"))
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
    return SyncConfig(
        hours=hours,
        db_path=get("CALLS_DB_PATH") or "calls.db",
        authorization=authorization,
        user_ids=user_ids,
        timeout=timeout,
        base_url=base_url,
        voice_rep=voice_rep,
    )


def report_to_dict(rep: SyncReport, as_of: datetime) -> dict[str, Any]:
    applied = rep.applied
    out: dict[str, Any] = {
        "as_of": as_of.isoformat(),
        "released_callbacks": rep.released,
        "unread": rep.unread,
        "added": applied.added,
        "add_failed": [
            {"rep_id": r, "phone": p, "status": s, "detail": d}
            for r, items in sorted(applied.add_failed.items())
            for p, s, d in items
        ],
        "removed": [{"rep_id": r, "entry_id": e, "reason": why} for r, e, why in applied.removed],
        "remove_failed": [
            {"rep_id": r, "entry_id": e, "status": s, "detail": d}
            for r, e, s, d in applied.remove_failed
        ],
        "map_written": rep.written,
        "map_rejected": rep.rejected,
        "rate_limited_for": applied.rate_limited_for,
        "needs_review": {
            "conflicts": rep.plan.conflicts,
            "awaiting_outcome": rep.plan.awaiting_outcome,
            "held": rep.plan.held,
            "foreign": [{"rep_id": r, "entry_id": e, "number": n} for r, e, n in rep.plan.foreign],
        },
    }
    # counts only: safe for an alert channel (the lists above hold phone numbers)
    out["counts"] = {
        "released_callbacks": len(rep.released),
        "unread_queues": len(rep.unread),
        "added": sum(len(v) for v in applied.added.values()),
        "add_failed": len(out["add_failed"]),
        "removed": len(out["removed"]),
        "remove_failed": len(out["remove_failed"]),
        "map_written": len(rep.written),
        "map_rejected": len(rep.rejected),
        "conflicts": len(rep.plan.conflicts),
        "awaiting_outcome": len(rep.plan.awaiting_outcome),
        "foreign": len(rep.plan.foreign),
        "held": len(rep.plan.held),
    }
    out["ok"] = not (
        rep.unread
        or applied.add_failed
        or applied.remove_failed
        or rep.rejected
        or applied.rate_limited_for is not None
    )
    return out


def run_tick(
    store: CallStore,
    config: SyncConfig,
    as_of: datetime,
    *,
    transport: Transport | None = None,
    chunk_size: int = 50,
) -> dict[str, Any]:
    """One tick on an open store under the per-database tick lock; `TickBusy` if another
    tick (another process, or another request of the API) is running."""
    client = AircallQueueClient(
        transport or UrllibTransport(timeout=config.timeout),
        config.authorization,
        base_url=config.base_url,
    )
    with TickLock(store.path):
        rep = sync_queues(
            store,
            client,
            config.user_ids,
            as_of,
            chunk_size=chunk_size,
            hours=config.hours,
            voice_reps=(config.voice_rep,) if config.voice_rep else (),
        )
    return report_to_dict(rep, as_of)


def run(
    config: SyncConfig,
    as_of: datetime,
    *,
    transport: Transport | None = None,
    chunk_size: int = 50,
) -> dict[str, Any]:
    with CallStore(config.db_path) as store:
        return run_tick(store, config, as_of, transport=transport, chunk_size=chunk_size)


def _as_of(value: str | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if when.tzinfo is None:
        raise argparse.ArgumentTypeError("--as-of needs a UTC offset")
    return when


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    *,
    transport: Transport | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="calls-sync-queues", description=__doc__.split("\n")[0])
    parser.add_argument("--as-of", type=_as_of, default=None, help="ISO time with offset")
    parser.add_argument("--chunk-size", type=int, default=50, help="numbers per add call")
    args = parser.parse_args(argv)
    try:
        if args.chunk_size < 1:
            raise ConfigError("--chunk-size must be >= 1")
        config = config_from_env(os.environ if env is None else env)
    except ConfigError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2
    as_of = args.as_of or datetime.now(UTC)
    try:
        report = run(config, as_of, transport=transport, chunk_size=args.chunk_size)
    except TickBusy as exc:
        print(json.dumps({"ok": False, "skipped": "busy", "error": str(exc)}), file=sys.stderr)
        return 3
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
