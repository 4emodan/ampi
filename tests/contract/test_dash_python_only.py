"""Details of today's dash.py that the Rust pilot need not keep (design R2): the JSON-only /api/, `X-Ampi-Hub: web` on every
/api/ call, the exact legacy headers and CSP (`form-action 'none'`), the static files with their types, the 404s, the 16 KB
body limit, the field whitelists, and the error mapping. Skipped when AMPI_CT_DASH_IMPL is not python."""

from __future__ import annotations

import json

import pytest
from contract.dash_util import (  # noqa: F401  (dash: the fixture)
    COOKIE, HOST, KEY, SESSION, URL, DashHttp, dash, impl, session_cookies, start_dash,
)
from contract.fakes.tools_socket import CLOSE
from contract.harness import REPO

pytestmark = pytest.mark.skipif(impl().name != "python", reason="today's dash.py only (the Rust pilot is exempt, R2)")

STATIC = REPO / "src" / "ampi_tools" / "hub_static"
PAGES = {"/": "index.html", **{f"/{p}": f"{p}.html" for p in ("abilities", "topics", "watchers", "activity", "given", "setup",
                                                                "phone")}}
ASSETS = {"/hub.css": "text/css; charset=utf-8",
          **{f"/{n}.js": "text/javascript; charset=utf-8" for n in ("hub", "home", "abilities", "topics", "watchers",
                                                                     "activity", "given", "setup", "phone")}}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'none'; "
       "frame-ancestors 'none'; base-uri 'none'")
HEADERS = {"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
           "Referrer-Policy": "no-referrer", "Cache-Control": "no-store", "Cross-Origin-Opener-Policy": "same-origin",
           "Cross-Origin-Resource-Policy": "same-origin", "X-Robots-Tag": "noindex, nofollow"}
READS = ("home", "overview", "activity", "watchers", "abilities", "topics", "given", "phone")
POSTS = {"set": ("scope", "changes"), "role": ("scope", "role"), "pause": ("scopes",), "resume": ("scopes", "everything"),
         "stop": (), "forget": ("scope",), "deliver": ("scope", "topic"), "revoke": ("kind", "key"), "phoneset": ("changes",)}
BASE = {"X-Ampi-Hub": "web", "Cookie": f"{COOKIE}={SESSION}"}
JSON = {"Content-Type": "application/json", "Origin": URL}


def post(d, name, body=None, **headers):
    return d.http.request("POST", f"/api/{name}", {**BASE, **JSON, **headers},
                          body if isinstance(body, (str, bytes)) else json.dumps({} if body is None else body))


def get(d, path, **headers):
    return d.http.request("GET", path, {**BASE, **headers})


def assert_exact_headers(resp):
    for k, v in HEADERS.items():
        assert resp.headers.get(k.lower()) == [v], f"{k}: {resp.headers.get(k.lower())}"


# --- headers and cookie strings exactly -------------------------------------------------------------------------------

def test_the_legacy_headers_exactly_on_pages_errors_and_api_replies(dash):
    for resp in (dash.http.request("GET", "/"), get(dash, "/api/home"), dash.http.request("GET", "/nothing"),
                 dash.http.request("GET", "/api/home", host="evil.test"), post(dash, "stop"),
                 dash.http.request("GET", "/api/home")):
        assert_exact_headers(resp)


def test_the_session_cookie_strings_exactly(dash):
    dash.tools.on("web.login", {"ok": True, "session": SESSION})
    login = dash.http.request("POST", "/api/login", {"X-Ampi-Hub": "web", **JSON}, json.dumps({"k": KEY}))
    assert login.status == 200 and login.json() == {"ok": True}
    assert login.set_cookies == [f"__Host-ampi={SESSION}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=43200"]
    out = post(dash, "logout")
    assert out.status == 200 and out.json() == {"ok": True}
    assert out.set_cookies == ["__Host-ampi=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0"]


def test_the_login_request_carries_the_key_as_sent(dash):
    dash.tools.on("web.login", {"ok": True, "session": SESSION})
    dash.http.request("POST", "/api/login", {"X-Ampi-Hub": "web", **JSON}, json.dumps({"k": KEY}))
    dash.http.request("POST", "/api/login", {"X-Ampi-Hub": "web", **JSON}, json.dumps({"other": 1}))
    assert [s.request for s in dash.tools.seen("web.login")] == [{"cmd": "web.login", "key": KEY},
                                                                  {"cmd": "web.login", "key": None}]


# --- JSON only, X-Ampi-Hub on every /api/ -----------------------------------------------------------------------------

@pytest.mark.parametrize("ctype", ["application/x-www-form-urlencoded", "text/plain", "multipart/form-data; boundary=x",
                                   None])
def test_posts_must_be_json(dash, ctype):
    headers = {**BASE, "Origin": URL, **({"Content-Type": ctype} if ctype else {})}
    for path in ("/api/login", "/api/stop"):
        resp = dash.http.request("POST", path, headers, "k=abc&x=1")
        assert (resp.status, resp.json()) == (415, {"error": "send JSON"})
    assert not dash.tools.seen()


def test_json_content_type_may_carry_parameters_and_any_case(dash):
    resp = post(dash, "stop", {}, **{"Content-Type": "Application/JSON; charset=utf-8"})
    assert resp.status == 200


def test_chunked_bodies_are_refused(dash):
    resp = post(dash, "stop", "0\r\n\r\n", **{"Transfer-Encoding": "chunked"})
    assert resp.status == 415


@pytest.mark.parametrize("hub", [None, "", "yes", "WEB"])
def test_x_ampi_hub_web_is_required_on_every_api_call(dash, hub):
    extra = {"X-Ampi-Hub": hub} if hub is not None else {}
    base = {"Cookie": f"{COOKIE}={SESSION}", **extra}
    calls = [("GET", "/api/home", {}, ""), ("GET", "/api/nothing", {}, ""),
             ("POST", "/api/login", {**JSON}, json.dumps({"k": KEY})), ("POST", "/api/logout", {**JSON}, "{}"),
             ("POST", "/api/stop", {**JSON}, "{}")]
    for method, path, extra_headers, body in calls:
        resp = dash.http.request(method, path, {**base, **extra_headers}, body)
        assert (resp.status, resp.json()) == (403, {"error": "open the page instead"}), (method, path)
    assert not dash.tools.seen()


def test_the_pages_and_static_files_need_no_header_and_no_sign_in(dash):
    assert dash.http.request("GET", "/").status == 200
    assert not dash.tools.seen()


# --- static files ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path,name", sorted(PAGES.items()))
def test_pages_are_the_installed_html(dash, path, name):
    resp = dash.http.request("GET", path)
    assert resp.status == 200 and resp.header("Content-Type") == "text/html; charset=utf-8"
    assert resp.body == (STATIC / name).read_bytes()
    assert resp.header("Content-Length") == str(len(resp.body))
    assert resp.header("Connection") == "close"


@pytest.mark.parametrize("path,ctype", sorted(ASSETS.items()))
def test_assets_are_the_installed_files_with_their_types(dash, path, ctype):
    resp = dash.http.request("GET", path)
    assert resp.status == 200 and resp.header("Content-Type") == ctype
    assert resp.body == (STATIC / path[1:]).read_bytes()


def test_head_answers_the_headers_without_a_body(dash):
    resp = dash.http.request("HEAD", "/hub.css")
    assert resp.status == 200 and resp.body == b""
    assert resp.header("Content-Length") == str((STATIC / "hub.css").stat().st_size)
    assert_exact_headers(resp)


def test_a_query_string_does_not_change_the_page(dash):
    assert dash.http.request("GET", "/?x=1&y=2").body == (STATIC / "index.html").read_bytes()


# --- 404s and methods -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/nope", "/index.html", "/abilities.html", "/static/hub.css", "/address-book",
                                  "/address-book.html", "/address-book.js", "/hub.js.map", "/..", "/%2e%2e/etc/passwd",
                                  "/hub.css/", "/Hub.css", "/api"])
def test_unknown_paths_are_404_json(dash, path):
    resp = dash.http.request("GET", path)
    assert (resp.status, resp.json()) == (404, {"error": "not found"})
    assert resp.header("Content-Type") == "application/json; charset=utf-8"


# /login is the sign-in link's path (b047d0c): dash.py moves a well-formed key into the fragment, anything else goes home.
@pytest.mark.parametrize("query, location", [("", "/ampi/"), ("?k=" + "a" * 43, "/ampi/#k=" + "a" * 43),
                                             ("?k=short", "/ampi/"), ("?k=" + "a" * 43 + "&k=" + "b" * 43, "/ampi/")])
def test_login_redirects_into_the_fragment(dash, query, location):
    resp = dash.http.request("GET", "/login" + query)
    assert (resp.status, resp.header("Location")) == (303, location)
    assert not dash.tools.seen()


def test_unknown_and_wrong_method_api_paths_are_404_after_the_session_check(dash):
    for method, path in (("GET", "/api/nope"), ("GET", "/api/stop"), ("POST", "/api/home"), ("GET", "/api/set"),
                         ("POST", "/api/Stop"), ("GET", "/api/home/x")):
        resp = dash.http.request(method, path, {**BASE, **JSON}, "{}" if method == "POST" else b"")
        assert (resp.status, resp.json()) == (404, {"error": "not found"}), (method, path)
    no_cookie = dash.http.request("GET", "/api/nope", {"X-Ampi-Hub": "web"})
    assert (no_cookie.status, no_cookie.json()) == (401, {"error": "signed out: send /dashboard to Ampi"})
    assert not dash.tools.seen()


def test_other_methods_on_pages(dash):
    post_page = dash.http.request("POST", "/", {"Content-Type": "application/json"}, "{}")
    assert (post_page.status, post_page.json()) == (405, {"error": "not allowed"})
    for method in ("DELETE", "PUT", "OPTIONS", "PATCH"):
        resp = dash.http.request(method, "/")
        assert resp.status == 501 and resp.text == "bad request"  # (http.server: no do_<method>; its error page is replaced)
        assert_exact_headers(resp)


def test_an_unsupported_http_version_gets_the_bare_words_and_no_headers(dash):
    import socket
    with socket.socket(socket.AF_UNIX) as s:  # (http.server answers HTTP/0.9 style when the request line was refused)
        s.settimeout(10)
        s.connect(dash.http.path)
        s.sendall(b"GET / HTTP/2.0\r\nHost: ampi.test\r\n\r\n")
        raw = b""
        while part := s.recv(4096):
            raw += part
    assert raw == b"bad request"


# --- the checks on every /api/ request ------------------------------------------------------------------------------------

def test_host_must_be_the_one_host_header(dash):
    dup = dash.http.request("GET", "/api/home", [("Host", HOST), ("Host", HOST), *BASE.items()], host=None)
    assert dup.status == 421 and dup.json() == {"error": "wrong address"}
    missing = dash.http.request("GET", "/api/home", BASE, host=None)
    assert missing.status == 421
    assert not dash.tools.seen()


def test_a_get_may_carry_the_exact_origin_or_none(dash):
    assert get(dash, "/api/home", Origin=URL).status == 200
    assert get(dash, "/api/home").status == 200
    other = get(dash, "/api/home", Origin="https://evil.test")
    assert (other.status, other.json()) == (403, {"error": "cross-site request refused"})


@pytest.mark.parametrize("site", ["cross-site", "same-site", "none", "Same-Origin", ""])
def test_sec_fetch_site_other_than_same_origin_is_refused(dash, site):
    resp = get(dash, "/api/home", **{"Sec-Fetch-Site": site})
    assert (resp.status, resp.json()) == (403, {"error": "cross-site request refused"})
    assert not dash.tools.seen()


def test_a_post_without_origin_is_refused_even_for_json(dash):
    resp = dash.http.request("POST", "/api/stop", {**BASE, "Content-Type": "application/json"}, "{}")
    assert (resp.status, resp.json()) == (403, {"error": "cross-site request refused"})


@pytest.mark.parametrize("cookie", [f"{COOKIE}={SESSION}; {COOKIE}={SESSION}", f"x={SESSION}", f"{COOKIE}=short",
                                    f"{COOKIE}={SESSION}x", f"{COOKIE}= {SESSION}"])
def test_the_session_cookie_must_be_one_well_formed_value(dash, cookie):
    resp = dash.http.request("GET", "/api/home", {"X-Ampi-Hub": "web", "Cookie": cookie})
    assert (resp.status, resp.json()) == (401, {"error": "signed out: send /dashboard to Ampi"})
    assert not dash.tools.seen()


def test_the_session_cookie_is_found_among_others_and_across_cookie_headers(dash):
    one = dash.http.request("GET", "/api/home", {"X-Ampi-Hub": "web", "Cookie": f"a=1; {COOKIE}={SESSION}; b=2"})
    two = dash.http.request("GET", "/api/home", [("X-Ampi-Hub", "web"), ("Cookie", "a=1"), ("Cookie", f"{COOKIE}={SESSION}")])
    assert one.status == two.status == 200
    assert {s.request["session"] for s in dash.tools.seen("hub.home")} == {SESSION}
    both = dash.http.request("GET", "/api/home", [("X-Ampi-Hub", "web"), ("Cookie", f"{COOKIE}={SESSION}"),
                                                   ("Cookie", f"{COOKIE}={SESSION}")])
    assert both.status == 401


# --- the daemon requests ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name", READS)
def test_each_read_endpoint_asks_its_hub_command_with_scope_chat(dash, name):
    resp = get(dash, f"/api/{name}")
    assert resp.status == 200 and resp.json() == {"ok": True}  # (the daemon's whole reply, ok included)
    assert [s.request for s in dash.tools.seen()] == [{"cmd": f"hub.{name}", "session": SESSION, "scope": "chat"}]


def test_read_queries_pass_only_the_four_names_and_a_numeric_before(dash):
    get(dash, "/api/activity?scope=watcher%3Ax&name=n1&op=gmail.send&status=failed&junk=1&cmd=evil&before=12")
    get(dash, "/api/activity?scope=a&scope=b")
    get(dash, "/api/activity?before=abc&name=")
    get(dash, "/api/activity?before=1234567890123456")  # 16 digits
    get(dash, "/api/activity?before=123456789012345")  # 15 digits
    got = [s.request for s in dash.tools.seen()]
    base = {"cmd": "hub.activity", "session": SESSION}
    assert got == [{**base, "scope": "watcher:x", "name": "n1", "op": "gmail.send", "status": "failed", "before": 12},
                   {**base, "scope": "a"},
                   {**base, "scope": "chat"},  # (a blank name is dropped by the query parser)
                   {**base, "scope": "chat"},
                   {**base, "scope": "chat", "before": 123456789012345}]


@pytest.mark.parametrize("name", sorted(POSTS))
def test_each_write_endpoint_passes_only_its_fields(dash, name):
    body = {"scope": "chat", "changes": {"a.b": ["x", "y"]}, "role": "owner", "scopes": ["chat"], "everything": True,
            "topic": "t1", "kind": "grant", "key": ["k", 1], "evil": "x", "cmd": "hub.evil", "session": "other"}
    full = post(dash, name, body)
    empty = post(dash, name, {})
    assert full.status == empty.status == 200
    seen = [s.request for s in dash.tools.seen()]
    base = {"cmd": f"hub.{name}", "session": SESSION}
    assert seen == [{**base, **{k: body[k] for k in POSTS[name]}}, {**base, **{k: None for k in POSTS[name]}}]


# --- errors from the daemon ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("error,status", [("signed out: open the link again", 401), ("this link was used", 401),
                                          ("signed out", 401), ("not signed out", 409), ("watcher not found", 409),
                                          ("", 409), (None, 409)])
def test_daemon_errors_map_to_401_or_409_with_the_text(dash, error, status):
    dash.tools.on("hub.home", {"ok": False, **({"error": error} if error is not None else {})})
    resp = get(dash, "/api/home")
    assert resp.status == status
    assert resp.json() == {"error": error or "refused"}
    assert not resp.set_cookies


def test_a_reply_that_is_not_an_object_is_a_409_refused(dash):
    dash.tools.on("hub.home", [1, 2])
    resp = get(dash, "/api/home")
    assert (resp.status, resp.json()) == (409, {"error": "refused"})


def test_ok_but_not_true_is_refused(dash):
    dash.tools.on("hub.home", {"ok": 0, "error": "no"})
    assert get(dash, "/api/home").status == 409


@pytest.mark.parametrize("how", ["closed", "down"])
def test_daemon_unreachable_or_hanging_up_is_503_with_a_fixed_text(dash, how):
    if how == "closed":
        dash.tools.on("hub.home", CLOSE)
    else:
        dash.tools.stop()
    resp = get(dash, "/api/home")
    assert (resp.status, resp.json()) == (503, {"error": "Ampi's tools service isn't reachable; try again"})
    assert_exact_headers(resp)


# --- body limits -----------------------------------------------------------------------------------------------------------

def padded(n: int) -> str:
    """A JSON object of exactly n bytes."""
    head, tail = '{"scope": "', '"}'
    return head + "x" * (n - len(head) - len(tail)) + tail


def test_a_body_of_exactly_16_kb_is_read_and_one_byte_more_is_413(dash):
    ok = post(dash, "forget", padded(16 * 1024))
    assert ok.status == 200 and len(dash.tools.seen("hub.forget")[0].request["scope"]) > 16000
    big = post(dash, "forget", padded(16 * 1024 + 1))
    assert (big.status, big.json()) == (413, {"error": "too big"})
    assert len(dash.tools.seen("hub.forget")) == 1


@pytest.mark.parametrize("length", ["abc", "-1", "1e3", "1234567", "0x10", ""])
def test_a_content_length_that_is_not_1_to_6_digits_is_413(dash, length):
    resp = dash.http.request("POST", "/api/stop", {**BASE, **JSON}, "", length=length)
    assert (resp.status, resp.json()) == (413, {"error": "too big"})


def test_a_post_without_content_length_is_413(dash):
    resp = dash.http.request("POST", "/api/stop", {**BASE, **JSON}, "{}", length=None)
    assert resp.status == 413


@pytest.mark.parametrize("body,error", [("not json", "bad JSON"), ("", "bad JSON"), ("[1]", "send a JSON object"),
                                        ('"x"', "send a JSON object"), ("null", "send a JSON object"),
                                        ("[" * 10000, "bad JSON")])
def test_bad_bodies_are_400(dash, body, error):
    resp = post(dash, "stop", body)
    assert (resp.status, resp.json()) == (400, {"error": error})
    assert not dash.tools.seen()


def test_the_body_of_a_sign_out_must_be_json_too(dash):
    resp = dash.http.request("POST", "/api/logout", {**BASE, "Origin": URL}, "x")
    assert resp.status == 415 and not dash.tools.seen("web.logout")


# --- start-up configuration ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("url", [None, "", "http://ampi.test", "https://Ampi.test", "https://ampi.test/x", "https://",
                                 "ampi.test", "https://a b"])
def test_ampi_dash_url_must_be_https_host(ct, targets, tools_sock, url):
    sock = ct.sock("dash.sock")
    proc = ct.start(ct.activated(sock, targets.dash), "dash-url",
                    env=ct.env(AMPI_DASH_URL=url, AMPI_TOOLS_SOCKET=str(tools_sock.path)))
    assert proc.wait_exit() != 0


def test_the_host_comes_from_the_configured_url(ct, targets, tools_sock):
    ok = start_dash(ct, targets, tools_sock, AMPI_DASH_URL="https://dash.example.org")
    assert DashHttp(ok.http.path).request("GET", "/api/home", {**BASE}, host="dash.example.org").status == 200
    assert DashHttp(ok.http.path).request("GET", "/api/home", {**BASE}, host=HOST).status == 421


def test_the_tools_socket_comes_from_the_environment(ct, targets, tools_sock):
    from contract.fakes.tools_socket import ToolsSocket
    other = ToolsSocket(ct.sock("other-tools.sock")).start()
    try:
        d = start_dash(ct, targets, other)
        assert get(d, "/api/home").status == 200
        assert other.seen("hub.home") and not tools_sock.seen()
    finally:
        other.stop()


def test_requests_are_served_one_connection_each_and_in_parallel(dash):
    import threading
    results = []

    def one():
        results.append(get(dash, "/api/home").status)

    threads = [threading.Thread(target=one) for _ in range(12)]
    [t.start() for t in threads]
    [t.join(20) for t in threads]
    assert results == [200] * 12
    assert session_cookies(get(dash, "/api/home")) == []
