"""UrllibTransport + AircallQueueClient over real HTTP against a local server (no Aircall)."""

from __future__ import annotations

import socket
import ssl
import urllib.error
from datetime import UTC, datetime

import pytest
from aircall_server import FakeAircallServer
from calls.aircall import AircallQueueClient, HttpCall, TransportError, basic_auth
from calls.transport import UrllibTransport

T0 = datetime(2026, 12, 9, 9, 0, tzinfo=UTC)
SECRET = "tok-secret-123"


@pytest.fixture
def aircall():
    with FakeAircallServer() as srv:
        yield srv


def client(srv, timeout=5.0, **kw):
    sleeps: list[float] = []
    c = AircallQueueClient(
        UrllibTransport(timeout=timeout),
        basic_auth("id", SECRET),
        base_url=srv.base_url,
        sleep=sleeps.append,
        clock=lambda: 0.0,
        now=lambda: T0,
        min_interval_seconds=0.0,
        **kw,
    )
    return c, sleeps


def test_read_queue_sends_auth_and_json_content_type_on_get(aircall):
    aircall.put(101, "+442079460001")
    c, _ = client(aircall)
    entries, reason = c.read_queue(101)
    assert reason == "" and [e.number for e in entries] == ["+442079460001"]
    method, path, headers, body = aircall.seen[0]
    assert (method, path, body) == ("GET", "/v1/users/101/dialer_campaign/phone_numbers", None)
    assert headers["Authorization"] == basic_auth("id", SECRET)
    assert headers["Content-Type"] == "application/json"  # bodyless requests too


def test_add_posts_json_and_delete_204_has_no_body(aircall):
    c, _ = client(aircall)
    assert c.add_numbers(101, ["+442079460001", "+442079460002"]).status == "ok"
    assert aircall.seen[-1][3] == {"phone_numbers": ["+442079460001", "+442079460002"]}
    entry = aircall.queues[101][0]["id"]
    res = c.delete_entry(101, entry)
    assert (res.status, res.http_status, res.body) == ("ok", 204, None)
    assert aircall.numbers(101) == ["+442079460002"]
    assert c.delete_entry(101, entry).detail == "already gone"  # real 404


def test_429_retry_after_is_read_from_the_real_response(aircall):
    aircall.answer("GET", "/phone_numbers", 429, {"error": "Too many"}, {"Retry-After": "7"})
    c, sleeps = client(aircall)
    entries, _ = c.read_queue(101)
    assert entries == [] and sleeps == [7.0]


def test_redirect_on_add_is_not_followed_and_not_resent(aircall):
    aircall.answer("POST", "/phone_numbers", 302, b"", {"Location": "/v1/elsewhere"})
    c, _ = client(aircall)
    res = c.add_numbers(101, ["+442079460001"])
    assert (res.status, res.http_status) == ("failed", 302)
    assert [m for m, *_ in aircall.seen] == ["POST"] and aircall.numbers(101) == []


def test_read_timeout_on_add_is_unknown_and_error_hides_credentials(aircall):
    aircall.answer("POST", "/phone_numbers?x=sig", 201, None, delay=1.0)
    c, _ = client(aircall, timeout=0.2)
    res = c.request("POST", f"{aircall.base_url}/users/101/dialer_campaign/phone_numbers?x=sig")
    assert res.status == "unknown"
    assert SECRET not in res.detail and "x=sig" not in res.detail
    assert sum(1 for m, *_ in aircall.seen if m == "POST") == 1  # never re-sent


def test_connection_refused_never_left_so_add_is_retried_then_failed():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()  # nothing listens here now
    c = AircallQueueClient(
        UrllibTransport(timeout=2),
        basic_auth("id", SECRET),
        base_url=f"http://127.0.0.1:{port}/v1",
        sleep=lambda s: None,
        min_interval_seconds=0.0,
        max_attempts=2,
    )
    res = c.add_numbers(101, ["+442079460001"])
    assert res.status == "failed" and res.detail.startswith("transport")


class RaisingOpener:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc

    def open(self, request, timeout):
        raise self.exc


@pytest.mark.parametrize(
    ("exc", "reached"),
    [
        (urllib.error.URLError(socket.gaierror(-2, "Name or service not known")), False),
        (urllib.error.URLError(ssl.SSLCertVerificationError("bad cert")), False),
        (urllib.error.URLError(ConnectionRefusedError()), False),
        (urllib.error.URLError(TimeoutError("timed out")), True),
        (ConnectionResetError(), True),
    ],
)
def test_error_mapping(exc, reached):
    with pytest.raises(TransportError) as err:
        UrllibTransport(opener=RaisingOpener(exc)).send(HttpCall("POST", "https://api.example/"))
    assert err.value.reached_vendor is reached


def test_body_size_cap(aircall):
    aircall.answer("GET", "/big", 200, b"x" * 2000)
    with pytest.raises(TransportError):
        UrllibTransport(timeout=5, max_body_bytes=1000).send(
            HttpCall("GET", f"{aircall.base_url}/big")
        )


def test_html_body_makes_the_queue_unread_not_empty(aircall):
    aircall.answer("GET", "/phone_numbers", 200, b"<html>maintenance</html>")
    c, _ = client(aircall)
    entries, reason = c.read_queue(101)
    assert entries is None and "numbers" in reason
