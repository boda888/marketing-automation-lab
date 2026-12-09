"""A local stand-in for the three Power Dialer endpoints on 127.0.0.1 (no Aircall call).

Queues live in memory; `script` holds one-off answers consumed in order before the fake
queue logic runs: (method, path suffix, status, headers, body, delay seconds).
"""

from __future__ import annotations

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PATH = re.compile(r"^/v1/users/(\d+)/dialer_campaign/phone_numbers(?:/(\d+))?$")


class FakeAircallServer:
    def __init__(self) -> None:
        self.queues: dict[int, list[dict]] = {}
        self.seen: list[tuple[str, str, dict[str, str], object]] = []
        self.script: list[tuple[str, str, int, dict[str, str], object, float]] = []
        self.next_id = 5000
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def _reply(self, status: int, body: object, headers: dict[str, str]) -> None:
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                if body is None:
                    data = b""
                self.send_response(status)
                if data and not isinstance(body, bytes):
                    self.send_header("Content-Type", "application/json")
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                payload = json.loads(raw) if raw else None
                with fake.lock:
                    fake.seen.append((self.command, self.path, dict(self.headers), payload))
                    scripted = next(
                        (
                            s
                            for s in fake.script
                            if s[0] == self.command and self.path.endswith(s[1])
                        ),
                        None,
                    )
                    if scripted:
                        fake.script.remove(scripted)
                if scripted:
                    _, _, status, headers, body, delay = scripted
                    if delay:
                        time.sleep(delay)
                    self._reply(status, body, headers)
                    return
                m = PATH.match(self.path)
                if not m:
                    self._reply(404, {"error": "Not found"}, {})
                    return
                user, entry = int(m.group(1)), m.group(2)
                with fake.lock:
                    queue = fake.queues.setdefault(user, [])
                    if self.command == "GET":
                        self._reply(200, {"numbers": list(queue)}, {})
                    elif self.command == "POST":
                        for number in payload["phone_numbers"]:
                            fake.put(user, number)
                        self._reply(201, None, {})
                    elif self.command == "DELETE":
                        before = len(queue)
                        queue[:] = [e for e in queue if e["id"] != int(entry)]
                        self._reply(204 if len(queue) < before else 404, None, {})

            do_GET = do_POST = do_DELETE = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def put(self, user: int, number: str, called: bool = False) -> int:
        self.next_id += 1
        self.queues.setdefault(user, []).append(
            {
                "id": self.next_id,
                "number": number,
                "called": called,
                "created_at": "2026-12-09T09:00:00.000Z",
            }
        )
        return self.next_id

    def answer(self, method, suffix, status, body=None, headers=None, delay=0.0) -> None:
        self.script.append((method, suffix, status, headers or {}, body, delay))

    def numbers(self, user: int) -> list[str]:
        return [e["number"] for e in self.queues.get(user, [])]

    def __enter__(self) -> FakeAircallServer:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()
