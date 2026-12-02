"""CLI: raw events (JSON Lines) -> send-cohort funnel (JSON).

    python -m reporting examples/demo-events.jsonl --attributes examples/demo-leads.json \
        --as-of 2026-12-02T00:00:00+00:00 --by segment,signal --tz Europe/Amsterdam

Rejected events and conflicting redeliveries are reported in the output, never dropped
silently; exit code 1 when any event was rejected or conflicted, so a pipeline notices.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .events import EventError, EventLog, parse_time
from .funnel import funnel
from .leads import build_lead_table


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise SystemExit(f"{path}:{n}: invalid JSON ({exc.msg})") from exc
    return rows


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="reporting", description=__doc__.splitlines()[0])
    p.add_argument("events", type=Path)
    p.add_argument("--attributes", type=Path, help="JSON: e-mail -> {segment, signal}")
    p.add_argument("--as-of", required=True, help="ISO 8601 with offset")
    p.add_argument("--by", default="segment")
    p.add_argument("--tz", default="UTC")
    p.add_argument("--grain", default="week", choices=("week", "month"))
    p.add_argument("--maturity-days", type=int, default=14)
    args = p.parse_args(argv)

    try:
        as_of = parse_time(args.as_of, "--as-of")
    except EventError as exc:
        p.error(str(exc))
    log = EventLog().ingest(read_jsonl(args.events))
    attrs = json.loads(args.attributes.read_text()) if args.attributes else None
    table = build_lead_table(log, attrs)
    report = funnel(
        table,
        as_of=as_of,
        by=[f for f in args.by.split(",") if f],
        tz=args.tz,
        grain=args.grain,
        maturity_days=args.maturity_days,
    ).as_dict()
    report["ingest"] = {
        "events": len(log),
        "duplicates": log.duplicates,
        "conflicts": [f"{a.source}:{a.event_id}" for a, _ in log.conflicts],
        "rejected": [reason for _, reason in log.rejected],
        "unattributed": [f"{e.source}:{e.event_id} ({why})" for e, why in table.unattributed],
    }
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 1 if log.rejected or log.conflicts else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
