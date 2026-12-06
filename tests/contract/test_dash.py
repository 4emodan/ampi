"""The dashboard's contract that both implementations keep (design R2, stage 1b P4): today's dash.py and the Rust pilot.

What must stay: socket activation (fd 3, LISTEN_PID), the daemon requests it sends (web.login, web.logout, hub.<x> with the
session and scope), the session cookie's name and attributes, the Host / Origin / Sec-Fetch-Site refusals, the no-store,
frame-denial and CSP headers on every response, and the behaviour with the daemon down or saying "signed out".

Written once against a route table (dash_util.py: AMPI_CT_DASH_IMPL = python (default) | rust). What only today's Python
does (JSON-only API, X-Ampi-Hub, exact CSP, static files, body limit) is in test_dash_python_only.py.
"""

from __future__ import annotations

import pytest
from contract.dash_util import (  # noqa: F401  (dash: the fixture)
    CLEARED_COOKIE_ATTRS, COOKIE, HOST, KEY, SESSION, SESSION_COOKIE_ATTRS, URL, dash, impl, session_cookies,
)

R = impl()
HOME_REPLY = {"ok": True, "stopped": False}


def hub_calls(d, since: int = 0):
    return [s for s in d.tools.seen()[since:] if s.cmd and s.cmd.startswith(("hub.", "web."))]


def prepared(d) -> int:
    """Lets the implementation fetch what a write needs first (Rust: the page's csrf token, which costs a hub.home);
    returns the mark from which the test's own daemon requests are counted."""
    R.prepare(d.http)
    return len(d.tools.seen())


def assert_security_headers(resp, what=""):
    """On every response, whatever its status."""
    where = f"{what or resp.raw_head.splitlines()[0]}"
    assert "no-store" in (resp.header("Cache-Control") or ""), f"Cache-Control on {where}: {resp.raw_head}"
    assert resp.header("X-Frame-Options") == "DENY", f"X-Frame-Options on {where}"
    csp = resp.header("Content-Security-Policy") or ""
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp, f"CSP on {where}: {csp!r}"


# --- socket activation ------------------------------------------------------------------------------------------

def start_directly(ct, targets, tools_sock, **env):
    return ct.start(targets.dash, "dash-direct",
                    env=ct.env(AMPI_DASH_URL=URL, AMPI_TOOLS_SOCKET=str(tools_sock.path), **env))


def test_refuses_to_start_without_socket_activation(ct, targets, tools_sock):
    proc = start_directly(ct, targets, tools_sock)
    assert proc.wait_exit() != 0


def test_refuses_to_start_when_listen_pid_is_not_its_own(ct, targets, tools_sock):
    # A real listening socket on fd 3 and LISTEN_FDS=1, but LISTEN_PID names another process (`env` execs, keeping the pid).
    import socket as _socket
    sock = ct.sock("dash-wrongpid.sock")
    proc = ct.start(ct.activated(sock, ["env", "LISTEN_PID=1", *targets.dash]), "dash-wrong-pid",
                    env=ct.env(AMPI_DASH_URL=URL, AMPI_TOOLS_SOCKET=str(tools_sock.path)))
    assert proc.wait_exit() != 0
    served = b""
    try:  # nothing may be served: the socket is gone with the process (refused) or, at worst, silent
        with _socket.socket(_socket.AF_UNIX) as s:
            s.settimeout(2)
            s.connect(str(sock))
            s.sendall(f"GET / HTTP/1.1\r\nHost: {HOST}\r\nConnection: close\r\n\r\n".encode())
            served = s.recv(4096)
    except OSError:
        pass
    assert served == b""


def test_serves_on_the_activated_socket(ct, dash):
    dash.tools.on(R.read_cmd, HOME_REPLY)
    assert R.read(dash.http).status == 200
    assert dash.proc.alive()


# --- sign in, read, write, sign out ------------------------------------------------------------------------------

def test_sign_in_sends_web_login_and_sets_the_session_cookie(dash):
    dash.tools.on("web.login", {"ok": True, "session": SESSION})
    resp = R.sign_in(dash.http)
    assert resp.status == R.login_ok
    assert dash.tools.wait_request("web.login").request == {"cmd": "web.login", "key": KEY}
    cookies = session_cookies(resp)
    assert len(cookies) == 1 and resp.set_cookies.__len__() == 1
    name, value, attrs = cookies[0]
    assert (name, value) == (COOKIE, SESSION)
    assert attrs == SESSION_COOKIE_ATTRS  # Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=43200, no Domain
    assert_security_headers(resp, "sign-in")


def test_sign_in_refused_by_the_daemon_sets_no_cookie(dash):
    dash.tools.on("web.login", {"ok": False, "error": "this link was used or is too old"})
    resp = R.sign_in(dash.http)
    assert resp.status == R.login_refused
    assert not resp.set_cookies
    assert_security_headers(resp, "refused sign-in")


def test_sign_out_sends_web_logout_and_clears_the_cookie(dash):
    resp = R.sign_out(dash.http)
    assert resp.status == R.logout_ok
    assert dash.tools.wait_request("web.logout").request == {"cmd": "web.logout", "session": SESSION}
    cookies = session_cookies(resp)
    assert len(cookies) == 1
    name, value, attrs = cookies[0]
    assert (name, value) == (COOKIE, "") and attrs == CLEARED_COOKIE_ATTRS
    assert_security_headers(resp, "sign-out")


def test_a_read_sends_one_hub_request_with_session_and_scope(dash):
    dash.tools.on(R.read_cmd, HOME_REPLY)
    resp = R.read(dash.http)
    assert resp.status == 200
    assert [s.request for s in hub_calls(dash)] == [{"cmd": R.read_cmd, "session": SESSION, "scope": "chat"}]
    assert not resp.set_cookies
    assert_security_headers(resp, "read")


def test_a_write_sends_one_hub_request_with_the_session(dash):
    mark = prepared(dash)
    resp = R.write(dash.http)
    assert resp.status == R.write_ok
    assert [s.request for s in hub_calls(dash, mark)] == [{"cmd": R.write_cmd, "session": SESSION}]
    assert_security_headers(resp, "write")


def test_a_daemon_error_on_a_write_is_a_refusal_that_keeps_the_session(dash):
    dash.tools.on(R.write_cmd, {"ok": False, "error": "that was already done"})
    resp = R.write(dash.http)
    assert resp.status == R.daemon_error
    assert not session_cookies(resp)
    assert_security_headers(resp, "refused write")


# --- signed out ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("cmd_of", ["read", "write"])
def test_the_daemons_signed_out_error_is_signed_out_handling(dash, cmd_of):
    cmd = R.read_cmd if cmd_of == "read" else R.write_cmd
    dash.tools.on(cmd, {"ok": False, "error": "signed out: send /dashboard to Ampi"})
    resp = getattr(R, cmd_of)(dash.http)
    assert resp.status == R.signed_out
    cookies = session_cookies(resp)
    if R.signed_out_clears_cookie:  # (stage 1b P7: only a "signed out" from a hub.* call clears it)
        assert [(c[1], c[2]) for c in cookies] == [("", CLEARED_COOKIE_ATTRS)]
    else:
        assert not cookies
    assert_security_headers(resp, "signed out")


@pytest.mark.parametrize("cookie", [None, f"{COOKIE}=" + "x" * 42, f"{COOKIE}=" + "x" * 44, f"{COOKIE}=" + "?" * 43,
                                    f"other={SESSION}", f"{COOKIE}="])
def test_no_usable_cookie_means_signed_out_and_no_hub_request(dash, cookie):
    resp = R.read(dash.http, session=None, cookie=cookie)
    assert resp.status == R.signed_out
    assert not hub_calls(dash)
    assert_security_headers(resp, "no cookie")


# --- Host, Origin, Sec-Fetch-Site ----------------------------------------------------------------------------------

@pytest.mark.parametrize("host", ["evil.test", "ampi.test.evil.test", "AMPI.TEST", "127.0.0.1"])
def test_wrong_host_is_421_and_nothing_reaches_the_daemon(dash, host):
    mark = prepared(dash)
    for resp in (R.read(dash.http, host=host), R.write(dash.http, host=host)):
        assert resp.status == 421
        assert_security_headers(resp, f"Host {host}")
    assert not hub_calls(dash, mark)


@pytest.mark.parametrize("origin", ["https://evil.test", "http://ampi.test", "https://ampi.test.evil.test",
                                    "https://ampi.test:8443", "null", None])
def test_a_write_needs_the_exact_origin(dash, origin):
    mark = prepared(dash)
    resp = R.write(dash.http, origin=origin)
    assert resp.status == 403
    assert not session_cookies(resp)
    assert not hub_calls(dash, mark)
    assert_security_headers(resp, f"Origin {origin}")


def test_a_write_with_the_exact_origin_goes_through(dash):
    assert R.write(dash.http, origin=URL).status == R.write_ok
    assert len(dash.tools.seen(R.write_cmd)) == 1


@pytest.mark.parametrize("which", ["read", "write"])
@pytest.mark.parametrize("site", ["cross-site"])
def test_sec_fetch_site_cross_site_is_refused(dash, which, site):
    # (a write is refused with 403 by both; a read is 403 on today's JSON API and rendered signed out by the Rust pages,
    # stage 1b §1 NavPolicy::SignedOut: either way nothing reaches the daemon)
    mark = prepared(dash)
    resp = getattr(R, which)(dash.http, sec_fetch=site)
    assert resp.status == (403 if which == "write" else R.cross_site_read)
    assert not hub_calls(dash, mark)
    assert not session_cookies(resp)
    assert_security_headers(resp, f"Sec-Fetch-Site {site}")


def test_sec_fetch_site_same_origin_is_fine(dash):
    assert R.read(dash.http, sec_fetch="same-origin").status == 200
    assert R.write(dash.http, sec_fetch="same-origin").status == R.write_ok


def test_a_sign_in_from_another_site_is_refused(dash):
    # (no session to protect, but it still creates one: it must not run for another site, or without an Origin)
    for origin in ("https://evil.test", None):
        resp = R.sign_in(dash.http, origin=origin)
        assert resp.status == 403 and not resp.set_cookies
    assert not dash.tools.seen("web.login")


# --- headers on every response, daemon down -------------------------------------------------------------------------

def test_every_response_carries_the_security_headers(dash):
    dash.tools.on(R.read_cmd, HOME_REPLY)
    responses = {
        "read": R.read(dash.http),
        "write": R.write(dash.http),
        "signed out": R.read(dash.http, session=None),
        "wrong host": R.read(dash.http, host="evil.test"),
        "cross-site": R.read(dash.http, sec_fetch="cross-site"),
        "bad origin": R.write(dash.http, origin="https://evil.test"),
        "unknown path": dash.http.request("GET", R.not_found_path),
        "unsupported method": dash.http.request("DELETE", "/", {"Origin": URL}),  # (with the Origin a non-GET needs)
    }
    assert responses["unknown path"].status == 404
    assert responses["unsupported method"].status in (405, 501)
    for what, resp in responses.items():
        assert_security_headers(resp, what)


@pytest.mark.parametrize("action", ["read", "write", "sign_in", "sign_out"])
def test_daemon_down_is_503(dash, action):
    R.prepare(dash.http)
    dash.tools.stop()  # (its socket file stays: connecting is refused)
    resp = getattr(R, action)(dash.http)
    assert resp.status == 503
    assert not session_cookies(resp)
    assert_security_headers(resp, f"{action} with the daemon down")
    assert dash.proc.alive()


def test_the_dashboard_goes_on_after_the_daemon_was_down(ct, dash, tools_sock):
    dash.tools.stop()
    assert R.read(dash.http).status == 503
    from contract.fakes.tools_socket import ToolsSocket
    again = ToolsSocket(tools_sock.path).start()  # (the daemon restarted at the same path)
    try:
        again.on(R.read_cmd, HOME_REPLY)
        assert R.read(dash.http).status == 200
    finally:
        again.stop()
