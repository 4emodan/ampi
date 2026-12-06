"""Helpers of the dashboard contract tests (test_dash.py, test_dash_python_only.py).

- DashHttp: HTTP/1.1 over a Unix socket, one request per connection (`Connection: close`), parsed by hand.
- start_dash / the `dash` fixture: the dashboard behind sd_activate with the fake tools socket (AMPI_TOOLS_SOCKET).
- IMPLS: the route table keyed by implementation (env AMPI_CT_DASH_IMPL = "python" (default) | "rust"). It says which path
  is a read, which is a write, and how a sign-in and a sign-out happen, so the invariants of design R2 / stage 1b P4 can
  be written once. The Python row is today's dash.py. The Rust row is written from docs/rust/stage1b-dashboard.md
  (sections 3, 5, 6 and P3, P7, P11) and is NOT validated yet: every guess in it is marked "(guess)".
"""

from __future__ import annotations

import json
import os
import re
import shlex
import socket
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode

import pytest
from contract.harness import wait_until

URL = "https://ampi.test"
HOST = "ampi.test"
KEY = "KKK" + "ey-_" * 10  # 43 characters of the sign-in key's alphabet
SESSION = "Aa1_-" * 8 + "Aa1"
assert len(KEY) == len(SESSION) == 43
COOKIE = "__Host-ampi"


# --- HTTP over a Unix socket ------------------------------------------------------------------------------------

@dataclass
class Resp:
    status: int
    reason: str
    headers: dict[str, list[str]]  # lower-case name -> values in order
    body: bytes
    raw_head: str = ""

    def header(self, name: str) -> str | None:
        values = self.headers.get(name.lower())
        return values[0] if values else None

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.body)

    @property
    def set_cookies(self) -> list[str]:
        return self.headers.get("set-cookie", [])


class DashHttp:
    """One request per connection. `headers` are added after Host (a dict, or a list of pairs for repeated names)."""

    def __init__(self, path):
        self.path = str(path)

    def request(self, method: str, target: str, headers=None, body: bytes | str = b"", host: str | None = HOST,
                length: str | None = "auto", version: str = "HTTP/1.1", timeout: float = 10.0) -> Resp:
        if isinstance(body, str):
            body = body.encode()
        pairs = [("Host", host)] if host is not None else []
        pairs += list(headers.items() if isinstance(headers, dict) else headers or [])
        pairs.append(("Connection", "close"))
        if length == "auto":
            if body or method in ("POST", "PUT"):
                pairs.append(("Content-Length", str(len(body))))
        elif length is not None:
            pairs.append(("Content-Length", length))
        head = f"{method} {target} {version}\r\n" + "".join(f"{k}: {v}\r\n" for k, v in pairs) + "\r\n"
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(timeout)
            s.connect(self.path)
            s.sendall(head.encode() + body)
            raw = b""
            try:
                while part := s.recv(65536):
                    raw += part
            except (ConnectionResetError, BrokenPipeError):
                pass
        return parse_response(raw, method)


def parse_response(raw: bytes, method: str = "GET") -> Resp:
    assert b"\r\n\r\n" in raw, f"no complete HTTP response: {raw[:200]!r}"
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    m = re.fullmatch(r"HTTP/1\.[01] (\d{3})(?: (.*))?", lines[0])
    assert m, f"bad status line {lines[0]!r}"
    headers: dict[str, list[str]] = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers.setdefault(name.strip().lower(), []).append(value.strip())
    length = headers.get("content-length")
    if method == "HEAD":
        body = b""
    elif length:
        body = body[:int(length[0])]
    return Resp(int(m[1]), m[2] or "", headers, body, head.decode("latin-1"))


# --- the dashboard process --------------------------------------------------------------------------------------

@dataclass
class Dash:
    proc: object
    http: DashHttp
    tools: object  # the fake tools socket
    ct: object


def start_dash(ct, targets, tools_sock, **env) -> Dash:
    impl()  # (the same check as at collection: the implementation and the target agree)
    sock = ct.sock("dash.sock")
    e = {"AMPI_DASH_URL": URL, "AMPI_TOOLS_SOCKET": str(tools_sock.path), **env}
    proc = ct.start(ct.activated(sock, targets.dash), "dash", env=ct.env(**e))
    proc.wait_for(sock.exists, what="the activation socket")  # (connections queue on it until the process serves)
    return Dash(proc, DashHttp(sock), tools_sock, ct)


@pytest.fixture
def dash(ct, targets, tools_sock):
    return start_dash(ct, targets, tools_sock)


# --- the route table ---------------------------------------------------------------------------------------------

class Impl:
    """How to do the shared things on one implementation. Every method returns a Resp; `origin`, `host`, `sec_fetch` and
    `cookie` can be overridden to make a request hostile (origin=None leaves the header out)."""

    name = ""
    read_cmd = "hub.home"      # the daemon request a read makes (with {"session", "scope": "chat"})
    write_cmd = "hub.stop"     # the daemon request a write makes (with {"session"} and nothing else)
    login_ok = 200             # status of a successful sign-in / sign-out / write
    logout_ok = 200
    write_ok = 200
    signed_out = 401           # no cookie, a bad cookie, or the daemon's "signed out" error
    login_refused = 401        # the daemon refused the key ("this link ...")
    daemon_error = 409         # any other daemon error on a write
    signed_out_clears_cookie = False  # a "signed out" error from a hub.* call answers a cookie with Max-Age=0
    cross_site_read = 403      # a read with Sec-Fetch-Site: cross-site (never reaches the daemon)
    not_found_path = "/no-such-page"
    page_path = "/"            # a page that needs no sign-in to be served (None: every page needs one)

    def cookie_header(self, session: str | None) -> dict:
        return {"Cookie": f"{COOKIE}={session}"} if session else {}

    def common(self, http, session, host, sec_fetch, cookie) -> dict:
        h = dict(self.cookie_header(session))
        if cookie is not None:
            h["Cookie"] = cookie
        if sec_fetch:
            h["Sec-Fetch-Site"] = sec_fetch
        return h

    def read(self, http, session=SESSION, *, host=HOST, sec_fetch=None, origin=None, cookie=None) -> Resp:
        raise NotImplementedError

    def write(self, http, session=SESSION, *, host=HOST, sec_fetch=None, origin=URL, cookie=None) -> Resp:
        raise NotImplementedError

    def sign_in(self, http, key=KEY, *, origin=URL) -> Resp:
        raise NotImplementedError

    def prepare(self, http) -> None:
        """Anything an implementation needs from the daemon before a test stops it (Rust: the page's csrf token)."""

    def sign_out(self, http, session=SESSION) -> Resp:
        raise NotImplementedError


class PythonImpl(Impl):
    """src/ampi_dash/dash.py today: JSON API under /api/, each call carrying `X-Ampi-Hub: web`."""

    name = "python"

    def _api(self, http, method, path, session, host, sec_fetch, origin, cookie, body=None) -> Resp:
        h = {"X-Ampi-Hub": "web", **self.common(http, session, host, sec_fetch, cookie)}
        if origin is not None:
            h["Origin"] = origin
        if body is not None:
            h["Content-Type"] = "application/json"
            return http.request(method, path, h, json.dumps(body), host=host)
        return http.request(method, path, h, host=host)

    def read(self, http, session=SESSION, *, host=HOST, sec_fetch=None, origin=None, cookie=None) -> Resp:
        return self._api(http, "GET", "/api/home", session, host, sec_fetch, origin, cookie)

    def write(self, http, session=SESSION, *, host=HOST, sec_fetch=None, origin=URL, cookie=None) -> Resp:
        return self._api(http, "POST", "/api/stop", session, host, sec_fetch, origin, cookie, body={})

    def sign_in(self, http, key=KEY, *, origin=URL) -> Resp:
        return self._api(http, "POST", "/api/login", None, HOST, None, origin, None, body={"k": key})

    def sign_out(self, http, session=SESSION) -> Resp:
        return self._api(http, "POST", "/api/logout", session, HOST, None, URL, None, body={})


class RustImpl(Impl):
    """The pilot of docs/rust/stage1b-dashboard.md: HTML pages and plain forms with a CSRF token (not validated yet).

    (guess) a read is `GET /` (Pulse, hub.home); a write is `POST /stop` (Pulse's "Stop everything", hub.stop) with the
    form's hidden `csrf` field, which the test reads off a signed-in page; sign-in is `GET /login?k=KEY` (a form, no daemon
    call) then `POST /login` with `k` (303 to the home page and the cookie); sign-out is `POST /logout` with the csrf.
    """

    name = "rust"
    login_ok = 303             # (guess) §5: 303 to ./ ; §3: POST handlers redirect
    logout_ok = 303            # (guess)
    write_ok = 303             # (guess) §3: "then 303 back to the page"
    signed_out = 401           # (guess) §4: "signed-out page"; the status is not written down
    login_refused = 401        # (guess) §5: "This link was used or is too old" page
    daemon_error = 409         # P11
    signed_out_clears_cookie = True  # P7
    cross_site_read = 401      # §1 / web-session NavPolicy::SignedOut: rendered as the signed-out page
    not_found_path = "/no-such-page"
    page_path = None           # (guess) a signed-out visit to / shows the signed-out page, not Pulse

    FORM = "application/x-www-form-urlencoded"

    _tokens: dict = {}

    def prepare(self, http) -> None:
        self.csrf(http, SESSION)

    def csrf(self, http, session) -> str:
        if (http.path, session) in self._tokens:
            return self._tokens[http.path, session]
        page = http.request("GET", "/", self.cookie_header(session))
        m = (re.search(r'name="csrf"[^>]*value="([^"]*)"', page.text)
             or re.search(r'value="([^"]*)"[^>]*name="csrf"', page.text))
        assert m, "(rust) the signed-in page has no hidden csrf field: update RustImpl.csrf"
        self._tokens[http.path, session] = m[1]
        return m[1]

    def read(self, http, session=SESSION, *, host=HOST, sec_fetch=None, origin=None, cookie=None) -> Resp:
        h = self.common(http, session, host, sec_fetch, cookie)
        if origin is not None:
            h["Origin"] = origin
        return http.request("GET", "/", h, host=host)

    def write(self, http, session=SESSION, *, host=HOST, sec_fetch=None, origin=URL, cookie=None) -> Resp:
        token = self.csrf(http, session)
        h = {"Content-Type": self.FORM, **self.common(http, session, host, sec_fetch, cookie)}
        if origin is not None:
            h["Origin"] = origin
        return http.request("POST", "/stop", h, urlencode({"csrf": token}), host=host)

    def sign_in(self, http, key=KEY, *, origin=URL) -> Resp:
        form = http.request("GET", f"/login?k={key}")
        assert form.status == 200, f"(rust) GET /login?k= should render the sign-in form, got {form.status}"
        h = {"Content-Type": self.FORM}
        if origin is not None:
            h["Origin"] = origin
        return http.request("POST", "/login", h, urlencode({"k": key}))

    def sign_out(self, http, session=SESSION) -> Resp:
        token = self.csrf(http, session)
        return http.request("POST", "/logout", {"Content-Type": self.FORM, "Origin": URL, **self.cookie_header(session)},
                            urlencode({"csrf": token}))


IMPLS: dict[str, Impl] = {"python": PythonImpl(), "rust": RustImpl()}
IMPL_NAME = os.environ.get("AMPI_CT_DASH_IMPL", "python")


def target_is_python_dash() -> bool:
    """Whether the dashboard under test (AMPI_CT_DASH, else the default) is today's dash.py."""
    value = os.environ.get("AMPI_CT_DASH")
    if not value:
        return True  # (conftest's default: a copy of src/ampi_dash/dash.py)
    return any(Path(part).name == "dash.py" or part == "ampi_dash.dash" for part in shlex.split(value))


def impl() -> Impl:
    """The route table of the implementation under test. Fails loudly (at collection) when AMPI_CT_DASH_IMPL and AMPI_CT_DASH
    disagree: a Rust binary judged by the Python route table (or the reverse) would pass or fail for the wrong reasons."""
    assert IMPL_NAME in IMPLS, f"AMPI_CT_DASH_IMPL must be one of {sorted(IMPLS)}"
    python_target = target_is_python_dash()
    what = "dash.py (or unset)" if python_target else "not dash.py"
    assert (IMPL_NAME == "python") == python_target, (
        f"AMPI_CT_DASH_IMPL={IMPL_NAME!r} but AMPI_CT_DASH={os.environ.get('AMPI_CT_DASH')!r} is {what}: "
        "set both to the same implementation")
    return IMPLS[IMPL_NAME]


# --- cookie parsing ----------------------------------------------------------------------------------------------

def parse_cookie(line: str) -> tuple[str, str, set[str]]:
    """'name=value; Path=/; Secure' -> (name, value, {"Path=/", "Secure"}) (attribute names compared as written)."""
    first, *attrs = [p.strip() for p in line.split(";")]
    name, _, value = first.partition("=")
    return name, value, set(attrs)


SESSION_COOKIE_ATTRS = {"Path=/", "Secure", "HttpOnly", "SameSite=Strict", "Max-Age=43200"}
CLEARED_COOKIE_ATTRS = {"Path=/", "Secure", "HttpOnly", "SameSite=Strict", "Max-Age=0"}


def session_cookies(resp: Resp) -> list[tuple[str, str, set[str]]]:
    return [c for c in map(parse_cookie, resp.set_cookies) if c[0] == COOKIE]
