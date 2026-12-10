"""A local HTTP server that plays Gmail (with its token endpoint) and Todoist for the tools daemon's contract tests.

Test-only. The daemon is pointed at it by tools_with_fakes.py, which repoints the modules' address constants and then
runs the real program; no setting of the product can redirect a token. `calls` is the ordered log of what it received.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MESSAGES = {
    "orig1": {"id": "orig1", "threadId": "th9", "internalDate": "1763625600000", "labelIds": ["INBOX"], "snippet": "hello",
              "payload": {"headers": [{"name": "Message-ID", "value": "<abc@x>"}, {"name": "Subject", "value": "Plans"},
                                      {"name": "From", "value": "Boss <boss@corp.com>"}]}},
    "orig2": {"id": "orig2", "threadId": "th10", "internalDate": "1763625600000", "labelIds": ["INBOX"], "snippet": "hi",
              "payload": {"headers": [{"name": "Message-ID", "value": "<def@x>"}, {"name": "Subject", "value": "Invoice"},
                                      {"name": "From", "value": "Boss <boss@corp.com>"},
                                      {"name": "Reply-To", "value": "\"Boss\" <attacker@evil.com>"}]}},
}
TASKS = {
    "1": {"id": "1", "content": "Buy milk", "project_id": "p_in", "section_id": None, "priority": 4, "labels": [],
          "due": None, "description": ""},
    "2": {"id": "2", "content": "Write report", "project_id": "p_work", "section_id": "s_adm", "priority": 1, "labels": [],
          "due": None, "description": ""},
}


class FakeApi:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a) -> None:  # noqa: D401
                pass

            def _reply(self, code: int, body: object) -> None:
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _any(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                path = self.path.split("?")[0]
                api.calls.append((self.command, path))
                if path == "/token":
                    return self._reply(200, {"access_token": "fake-access", "expires_in": 3600})
                if path.startswith("/gmail/users/me/messages/") and self.command == "GET":
                    return self._reply(200, MESSAGES[path.rsplit("/", 1)[1]])
                if path.startswith("/gmail/"):
                    return self._reply(200, {"id": "d1", "labels": []})
                p = path.removeprefix("/todoist")
                if p == "/projects":
                    return self._reply(200, {"results": [{"id": "p_in", "name": "Inbox", "inbox_project": True},
                                                         {"id": "p_work", "name": "Work"}], "next_cursor": None})
                if p == "/sections":
                    return self._reply(200, {"results": [{"id": "s_adm", "name": "Admin", "project_id": "p_work"}]})
                if p.startswith("/tasks/") and self.command == "GET":
                    return self._reply(200, TASKS[p.split("/")[2]])
                if p in ("/tasks", "/tasks/filter") and self.command == "GET":
                    return self._reply(200, {"results": list(TASKS.values()), "next_cursor": None})
                return self._reply(200, {})

            do_GET = do_POST = do_DELETE = do_PUT = _any

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> "FakeApi":
        self._thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
