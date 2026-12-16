"""Repo-level guardrails run in CI.

- every project has README.md, pyproject.toml and a non-empty tests/ dir
- .agent/state.json parses and has the fields the daily agent relies on
- every n8n workflow JSON parses, has unique node names and valid connections
- no HTTP Request node carries a literal key in its header / query parameters or URL: n8n
  hands the node's parameters in clear text to the error workflow (live n8n 2.49.9,
  research/notes/2026-12-16-R9-live-n8n-retry-dedupe-error-payload.md); keys belong in
  credentials
- research notes follow the template and research screenshots stay small
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE_KEYS = {"current_project", "projects", "next_steps", "last_run", "run_log"}


def check_projects(errors: list[str]) -> None:
    projects = sorted(p for p in (ROOT / "projects").iterdir() if p.is_dir())
    if not projects:
        errors.append("no projects/ found")
    for p in projects:
        for required in ("README.md", "pyproject.toml"):
            if not (p / required).is_file():
                errors.append(f"{p.name}: missing {required}")
        tests = p / "tests"
        if not tests.is_dir() or not any(tests.glob("test_*.py")):
            errors.append(f"{p.name}: no tests/test_*.py")


def check_state(errors: list[str]) -> None:
    path = ROOT / ".agent" / "state.json"
    try:
        state = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"state.json unreadable: {exc}")
        return
    missing = STATE_KEYS - state.keys()
    if missing:
        errors.append(f"state.json missing keys: {sorted(missing)}")
    known = {p["id"] for p in state.get("projects", [])}
    for p in state.get("projects", []):
        if p.get("status") in {"done", "in_progress"} and not (ROOT / p["path"]).is_dir():
            errors.append(f"state.json: project {p['id']} points to missing {p['path']}")
    cur = state.get("current_project")
    if cur and cur not in known:
        errors.append(f"state.json: current_project {cur!r} not in projects")


def check_n8n(errors: list[str]) -> None:
    for wf_path in ROOT.glob("projects/*/n8n/*.json"):
        rel = wf_path.relative_to(ROOT)
        try:
            wf = json.loads(wf_path.read_text())
        except json.JSONDecodeError as exc:
            errors.append(f"{rel}: invalid JSON ({exc})")
            continue
        names = [n.get("name") for n in wf.get("nodes", [])]
        if not names:
            errors.append(f"{rel}: no nodes")
        if len(names) != len(set(names)):
            errors.append(f"{rel}: duplicate node names")
        for src, outputs in wf.get("connections", {}).items():
            if src not in names:
                errors.append(f"{rel}: connection from unknown node {src!r}")
            for branch in outputs.get("main", []):
                for link in branch or []:
                    if link.get("node") not in names:
                        errors.append(f"{rel}: connection to unknown node {link.get('node')!r}")


HTTP_REQUEST = "n8n-nodes-base.httpRequest"
SECRET_NAME = re.compile(
    r"^(authorization|proxy-authorization|x-?api-?key|api[-_]?key|apikey|"
    r"(access|auth|api|bearer|refresh)?[-_]?token|secret|client[-_]?secret|password)$",
    re.IGNORECASE,
)
SECRET_QUERY = re.compile(
    r"[?&](api[-_]?key|apikey|access[-_]?token|auth[-_]?token|token|key|secret)=([^&#]*)",
    re.IGNORECASE,
)


def _is_reference(value: str) -> bool:
    """An n8n expression that pulls the value from elsewhere (``={{ ... }}``)."""
    return value.startswith("=") and "{{" in value


def inline_secrets(node: dict) -> list[str]:
    """Literal keys in an HTTP Request node's headers, query parameters or URL.

    Values that are expressions (``={{ $env.X }}``, ``={{ $('Config')... }}``) and empty
    values pass; a literal string or an expression without ``{{`` (``=Bearer abc``) fails.
    """
    if node.get("type") != HTTP_REQUEST:
        return []
    params = node.get("parameters") or {}
    found = []
    for field in ("headerParameters", "queryParameters"):
        for item in (params.get(field) or {}).get("parameters") or []:
            name, value = str(item.get("name", "")), item.get("value")
            literal = isinstance(value, str) and value.strip() and not _is_reference(value.strip())
            if SECRET_NAME.match(name.strip()) and literal:
                found.append(f"{field} {name!r}")
    for field in ("jsonHeaders", "jsonQuery"):
        text = params.get(field)
        if isinstance(text, str) and text.strip() and not _is_reference(text.strip()):
            try:
                pairs = json.loads(text)
            except json.JSONDecodeError:
                pairs = {}
            for name, value in pairs.items() if isinstance(pairs, dict) else []:
                if SECRET_NAME.match(str(name)) and isinstance(value, str) and value.strip():
                    found.append(f"{field} {name!r}")
    url = params.get("url")
    if isinstance(url, str):
        for match in SECRET_QUERY.finditer(url):
            value = match.group(2)
            if value and "{{" not in value:
                found.append(f"url query {match.group(1)!r}")
    return found


def check_n8n_secrets(errors: list[str]) -> None:
    for wf_path in sorted(ROOT.glob("projects/*/n8n/*.json")):
        try:
            wf = json.loads(wf_path.read_text())
        except json.JSONDecodeError:
            continue  # reported by check_n8n
        for node in wf.get("nodes", []):
            for where in inline_secrets(node):
                errors.append(
                    f"{wf_path.relative_to(ROOT)}: node {node.get('name')!r} has a literal "
                    f"key in {where}; use an n8n credential or an expression"
                )


NOTE_SECTIONS = ("## Question", "## Findings", "## Apply", "## Lab impact", "## Sources")
MAX_ASSET_BYTES = 300_000
ASSET_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}


def check_research(errors: list[str]) -> None:
    research = ROOT / "research"
    if not research.is_dir():
        return
    for note in sorted((research / "notes").glob("*.md")):
        if note.name.startswith("_"):
            continue
        text = note.read_text()
        missing = [h for h in NOTE_SECTIONS if h not in text]
        if missing:
            errors.append(f"research/notes/{note.name}: missing sections {missing}")
    for asset in sorted((research / "assets").glob("*")):
        if asset.name.startswith("."):
            continue
        if asset.suffix.lower() not in ASSET_SUFFIXES:
            errors.append(f"research/assets/{asset.name}: not an image")
        elif asset.stat().st_size > MAX_ASSET_BYTES:
            errors.append(f"research/assets/{asset.name}: larger than {MAX_ASSET_BYTES} bytes")
    try:
        tracks = json.loads((ROOT / ".agent" / "state.json").read_text())["research"]["tracks"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        errors.append("state.json: missing research.tracks")
        return
    for track_id, track in tracks.items():
        if not {"name", "last_researched"} <= set(track):
            errors.append(f"state.json: research track {track_id} needs name and last_researched")


def main() -> int:
    errors: list[str] = []
    check_projects(errors)
    check_state(errors)
    check_n8n(errors)
    check_n8n_secrets(errors)
    check_research(errors)
    for e in errors:
        print(f"ERROR: {e}")
    print("repo checks:", "FAILED" if errors else "OK")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
