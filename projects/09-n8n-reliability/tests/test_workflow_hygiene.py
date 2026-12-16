"""Repo rule: no literal keys in n8n HTTP Request nodes (scripts/check_repo.py).

A live n8n 2.49.9 run (research R9 2026-12-16) showed the Error Trigger item carries the
failing node's parameters in clear text: an ``Authorization`` value typed into Header
Parameters reached the error workflow as is, while the request headers were masked. The
kit enforces the rule on every workflow in the repo; these tests pin what it catches.
"""

import importlib.util
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("check_repo", REPO / "scripts" / "check_repo.py")
check_repo = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_repo)


def http_node(**params):
    base = {"method": "POST", "url": "https://api.vendor.example/v1/leads"}
    return {"name": "Push", "type": "n8n-nodes-base.httpRequest", "parameters": {**base, **params}}


def header(name, value):
    return {
        "sendHeaders": True,
        "headerParameters": {"parameters": [{"name": name, "value": value}]},
    }


def test_the_header_seen_in_the_live_run_is_refused():
    node = http_node(**header("Authorization", "Bearer FAKE-SECRET-123"))
    assert check_repo.inline_secrets(node) == ["headerParameters 'Authorization'"]


@pytest.mark.parametrize(
    "name, value",
    [
        ("X-API-Key", "sk_live_fake"),
        ("api_key", "abc"),
        ("token", "abc"),
        ("Authorization", "=Bearer abc"),  # an expression with no {{ }} is still a literal
    ],
)
def test_literal_values_under_secret_names_are_refused(name, value):
    assert check_repo.inline_secrets(http_node(**header(name, value)))


@pytest.mark.parametrize(
    "name, value",
    [
        ("Authorization", "={{ 'Bearer ' + $env.VENDOR_KEY }}"),
        ("X-API-Key", "={{ $('Config').first().json.key }}"),
        ("Authorization", ""),
        ("Accept", "application/json"),
        ("X-Request-Id", "lead-42"),
    ],
)
def test_expressions_empty_values_and_ordinary_headers_pass(name, value):
    assert check_repo.inline_secrets(http_node(**header(name, value))) == []


def test_query_parameters_json_headers_and_url_queries_are_checked():
    query = {"queryParameters": {"parameters": [{"name": "api_key", "value": "abc"}]}}
    assert check_repo.inline_secrets(http_node(**query)) == ["queryParameters 'api_key'"]
    json_headers = {"specifyHeaders": "json", "jsonHeaders": json.dumps({"x-api-key": "abc"})}
    assert check_repo.inline_secrets(http_node(**json_headers)) == ["jsonHeaders 'x-api-key'"]
    url = "https://server.vendor.example/api/v1/campaigns?api_key=abc123&limit=10"
    assert check_repo.inline_secrets(http_node(url=url)) == ["url query 'api_key'"]
    ok_url = "=https://server.vendor.example/api/v1/campaigns?api_key={{ $env.SL_KEY }}"
    assert check_repo.inline_secrets(http_node(url=ok_url)) == []
    expr_headers = {"specifyHeaders": "json", "jsonHeaders": "={{ JSON.stringify($json.h) }}"}
    assert check_repo.inline_secrets(http_node(**expr_headers)) == []


def test_other_node_types_are_not_checked():
    node = {"name": "Set", "type": "n8n-nodes-base.set", "parameters": header("token", "abc")}
    assert check_repo.inline_secrets(node) == []


def test_every_workflow_in_the_repo_passes_and_a_bad_one_is_reported(tmp_path, monkeypatch):
    errors: list[str] = []
    check_repo.check_n8n_secrets(errors)
    assert errors == []

    wf_dir = tmp_path / "projects" / "99-x" / "n8n"
    wf_dir.mkdir(parents=True)
    bad = {"nodes": [http_node(**header("Authorization", "Bearer abc"))], "connections": {}}
    (wf_dir / "push.json").write_text(json.dumps(bad))
    monkeypatch.setattr(check_repo, "ROOT", tmp_path)
    check_repo.check_n8n_secrets(errors)
    assert errors == [
        "projects/99-x/n8n/push.json: node 'Push' has a literal key in "
        "headerParameters 'Authorization'; use an n8n credential or an expression"
    ]
